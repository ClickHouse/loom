"""Write `tests/fixtures/previous_release.json`: each first-party client's name and the
highest version any release tag gives it, read from the tags' trees, the tag of the
highest final release (`tag`), and the read-only ops that earlier clients post from the
sources that read on their own (`reads`): that tag's, directly or through an SDK method
that posts one, and every build of the coding-agent plugin below its per-item entry.

`server/core/client_build.py` takes each client's per-item entry as the next minor above
that version, and `tests/unit/test_client_build.py` recomputes the entries from this file.
`tests/integration/test_plugin_per_item.py` runs the coding-agent plugins of the tag's
tree as earlier clients, and `tests/unit/test_per_item_census.py` checks the reads against
`client_build.EARLIER_AUTOMATIC_READS`, and that they were read below the plugin's entry
as it stands. The file stays pinned so later servers keep the entries: run by hand as a
module (`make previous-release`), never in CI. Standard library only.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from scripts.release import prepare

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "tests" / "fixtures" / "previous_release.json"

# A release tag: a final or a candidate.
_TAG = re.compile(r"v\d+\.\d+\.\d+(-rc\.\d+)?")
_MANIFEST_VERSION = re.compile(prepare.TOP_JSON, re.M)
# Where each client names its version in a tree, and the pattern that reads it.
CLIENTS: dict[str, tuple[str, re.Pattern[str]]] = {
    "loom-go": ("sdk/go/client.go", re.compile(r'^const Version = "(?P<v>[^"]+)"$', re.M)),
    "loom-py": (
        "sdk/python/loom/_version.py",
        re.compile(r'^__version__ = "(?P<v>[^"]+)"$', re.M),
    ),
    "loom-ruby": (
        "sdk/ruby/lib/clickhouse/loom/version.rb",
        re.compile(r'^\s*VERSION = "(?P<v>[^"]+)"$', re.M),
    ),
    "loom-rust": ("sdk/rust/Cargo.toml", re.compile(r'^version = "(?P<v>[^"]+)"$', re.M)),
    "loom-ts": ("sdk/typescript/package.json", _MANIFEST_VERSION),
}


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


def _release(version: str) -> tuple[int, int, int]:
    """A version as (major, minor, patch), its suffix dropped."""
    major, minor, patch = (re.split(r"[-+]", version, maxsplit=1)[0].split(".") + ["0"])[:3]
    return int(major), int(minor), int(patch)


def _shown(ref: str, path: str) -> str | None:
    """`path` as `ref`'s tree holds it; None where the tree has no such file."""
    shown = subprocess.run(
        ["git", "show", f"{ref}:{path}"], cwd=ROOT, capture_output=True, text=True
    )
    return shown.stdout if shown.returncode == 0 else None


def _version_at(tag: str, path: str, pattern: re.Pattern[str]) -> str | None:
    """The version `path` names in `tag`'s tree; None where the tree has no such file."""
    text = _shown(tag, path)
    match = pattern.search(text) if text is not None else None
    return match["v"] if match else None


def highest(tags: list[str]) -> dict[str, str]:
    """Each client's highest version over every release tag of `tags` that names one."""
    found: dict[str, str] = {}
    for tag in (t for t in tags if _TAG.fullmatch(t)):
        for client, (path, pattern) in CLIENTS.items():
            version = _version_at(tag, path, pattern)
            held = found.get(client)
            if version and (held is None or _release(version) > _release(held)):
                found[client] = version
    return dict(sorted(found.items()))


# The coding-agent plugin's hooks and library, which the Codex plugin and the code hook
# package copy.
PLUGIN_READERS = (
    "integrations/claude-code-plugin/hooks/*.mjs",
    "integrations/claude-code-plugin/lib/*.mjs",
)
# The sources of a release that read on their own: the plugin's, the other hook packages,
# the SDKs' framework integrations and sessions, the Java conversation window its chat
# memories read through, and the n8n chat memory. A test beside them is no client.
READERS = (
    *PLUGIN_READERS,
    "integrations/cline/hooks/*",
    "integrations/cursor/*.sh",
    "integrations/grep-shim/lib/*.mjs",
    "integrations/n8n/nodes/LoomMemory/*.ts",
    "sdk/java/src/main/java/com/clickhouse/loom/ConversationWindow.java",
    "sdk/python/loom/integrations/*.py",
    "sdk/python/loom/session.py",
    "sdk/typescript/src/integrations/*.ts",
    "sdk/typescript/src/session.ts",
)
# The plugins install from the default branch, which their marketplaces follow, not from a
# release tag, so every build below the plugin's per-item entry is an earlier client. The
# Codex plugin and the code hook package carry the same version.
PLUGIN = "loom-claude-code-plugin"
PLUGIN_MANIFEST = "integrations/claude-code-plugin/.claude-plugin/plugin.json"
_TEST = re.compile(r"(^|/)test[_.]|\.test\.")
# An op a source names: a quoted name, a `/v1/` path, or a client method chain
# (`client.memory.search(`). A name in backticks is prose: a comment or a docstring.
_QUOTED = re.compile(r"""["']([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)["']""")
_PATH = re.compile(r"/v1/([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)")
_CHAIN = re.compile(r"\.([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\(")
# The TypeScript agent, whose methods post ops under names that are no op: a call on an
# agent (`this.agent.recall(`) reads what its method's body posts (`this.call("<op>"`).
AGENT = "sdk/typescript/src/agent.ts"
_METHOD = re.compile(r"^  (?:async )?([a-z]\w*)\(", re.M)
_POSTS = re.compile(r'\bthis\.call\(\s*"([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)"')
_AGENT_CALL = re.compile(r"(?:\b|_)agent\.([a-z]\w*)\(")
# A Python integration that calls the agent's client a class attribute names
# (`client_name = "knowledge"`, then `getattr(self.agent, self.client_name).search(`).
_CLIENT_NAME = re.compile(r'^\s+client_name = "([a-z]+)"$', re.M)
_CLIENT_CALL = re.compile(r"\bclient\.([a-z]\w*)\(")


def _named(text: str) -> set[str]:
    """The op names `text` names."""
    chained = {f"{plane}.{verb}" for plane, verb in _CHAIN.findall(text)}
    return set(_QUOTED.findall(text)) | set(_PATH.findall(text)) | chained


def agent_methods(ref: str) -> dict[str, set[str]]:
    """Each method of `ref`'s TypeScript agent that posts an op, with the ops its body
    posts; none where the tree has no agent."""
    text = _shown(ref, AGENT) or ""
    heads = list(_METHOD.finditer(text))
    ends = [head.start() for head in heads[1:]] + [len(text)] if heads else []
    found: dict[str, set[str]] = {}
    for head, end in zip(heads, ends, strict=True):
        if posted := _POSTS.findall(text, head.end(), end):
            found.setdefault(head[1], set()).update(posted)
    return found


def _wrapped(text: str, methods: Mapping[str, set[str]]) -> set[str]:
    """The ops `text` posts through an SDK method whose name is no op: a method of the
    agent (`methods`), or a method of the Python agent's client a class attribute names."""
    through_agent = set().union(*(methods.get(m, set()) for m in _AGENT_CALL.findall(text)))
    verbs = _CLIENT_CALL.findall(text)
    return through_agent | {f"{p}.{v}" for p in _CLIENT_NAME.findall(text) for v in verbs}


# Where `OpSpec.read_only` stands among the positional arguments the SDK generator writes
# for an op: its tenth field (`tests/unit/test_previous_release.py` checks it).
READ_ONLY_ARG = 9


def read_only_ops(tag: str) -> set[str]:
    """The ops `tag`'s Python SDK marks read-only (`OpSpec.read_only`), by keyword or at
    its field's position (`READ_ONLY_ARG`)."""
    tree = ast.parse(_git("show", f"{tag}:sdk/python/loom/ops.py"))
    table = next(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "OPS"
    )
    assert isinstance(table, ast.Dict)
    out = set()
    for key, spec in zip(table.keys, table.values, strict=True):
        assert isinstance(key, ast.Constant) and isinstance(spec, ast.Call)
        flag = next((k.value for k in spec.keywords if k.arg == "read_only"), None)
        flag = flag if flag is not None else spec.args[READ_ONLY_ARG]
        if isinstance(flag, ast.Constant) and flag.value is True:
            out.add(str(key.value))
    return out


def tag_reads(tag: str) -> set[str]:
    """The names `tag`'s sources that read on their own (`READERS`) name, and the ops they
    post through an SDK method whose name is no op."""
    methods = agent_methods(tag)
    files = [
        f
        for f in _git("ls-tree", "-r", "--name-only", tag).split()
        if any(fnmatch.fnmatch(f, g) for g in READERS) and not _TEST.search(f)
    ]
    texts = [_git("show", f"{tag}:{f}") for f in files]
    return set().union(*(_named(text) | _wrapped(text, methods) for text in texts))


def plugin_entry() -> str:
    """The plugin's per-item entry, read as `scripts/release/prepare.py` reads the entries
    it checks."""
    return prepare.read(prepare.entry_pin(PLUGIN), ROOT)


def last_earlier_build(entry: str) -> str:
    """The last commit of HEAD's first-parent line whose plugin is a build below `entry`:
    the parent of the commit that moved the manifest to it or past it; HEAD while none has."""
    first_at_entry = ""
    for sha in _git("log", "--first-parent", "--format=%H", "--", PLUGIN_MANIFEST).split():
        version = _version_at(sha, PLUGIN_MANIFEST, _MANIFEST_VERSION)
        if version is not None and _release(version) < _release(entry):
            break
        first_at_entry = sha
    return f"{first_at_entry}^" if first_at_entry else "HEAD"


def plugin_reads(ref: str) -> set[str]:
    """The names any build of the plugin up to `ref` gave in its hooks and library: every
    line a commit added there, so a read a later build dropped is still named."""
    log = _git(
        "log", "--format=", "-p", "-U0", "--diff-merges=first-parent", ref, "--", *PLUGIN_READERS
    )
    named: set[str] = set()
    path = ""
    for line in log.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
        elif line.startswith("+") and not _TEST.search(path):
            named |= _named(line[1:])
    return named


def main() -> int:
    tags = _git("tag", "--list", "v*").split()
    clients, tag = highest(tags), prepare.highest_final(tags)
    if set(clients) != set(CLIENTS):
        print(f"no release tag names {sorted(set(CLIENTS) - set(clients))}", file=sys.stderr)
        return 1
    if tag is None:
        print("no final release tag", file=sys.stderr)
        return 1
    below = plugin_entry()
    ref = last_earlier_build(below)
    named = tag_reads(tag) | plugin_reads(ref)
    ops = sorted(named & (read_only_ops(tag) | read_only_ops(ref)))
    reads = {"plugin_below": below, "ops": ops}
    held = json.loads(OUT.read_text()) if OUT.exists() else {}
    OUT.write_text(
        json.dumps({**held, "clients": clients, "tag": tag, "reads": reads}, indent=2) + "\n"
    )
    print(
        f"wrote {OUT.relative_to(ROOT)}: {clients}, {len(ops)} reads of {tag} and of the "
        f"plugin's builds below {below}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
