#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript.

An umbrella (solution-style) root tsconfig — one that only references other
projects, typically with `"files": []` — cannot be indexed as a single
workspace: scip-typescript loads every referenced project at once and can
exhaust the heap. This helper expands that root to its member project
directories or explicit tsconfig files, and on a delta pass keeps only the
members that contain a changed path, or whose directory a changed `package.json`
above it is the nearest one to at either end of the window, a `package.json` link
changing when the file it names does (`manifest_links`). A change to a shared config
or lockfile, to an umbrella config the members are read from, or, where the workspace
`paths` rewrite runs, to a package's name or export targets (`exports_moved`) or to the
files its exports resolve to, by adding or deleting one or changing a link
(`sources_moved`), falls back to the full member set, and so does a TypeScript path that no
member owns when the window also selects a member or changes a manifest, a
lockfile, a tsconfig or a jsconfig. A window whose only changes are such paths
selects none: the merge keeps a document only from a member that owns it.

`plan` turns the selected members into indexer runs. scip-typescript indexes
every project a target references, recursively, in the same process, so one
process per member indexes a shared reference once for each member that
reaches it. The plan runs each project of the members' reference closures
once, a project with references through a generated config that extends it
without them, and lists for the merge which members' walks reached each run.
A referenced project whose documents the merge would drop for every member
that reaches it does not run.

`same-name` lists the tracked files a window's additions and deletions can take
from or give back to an `include` wildcard: those of an added or deleted file's name
beside it.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

_HERE = Path(__file__).resolve().parent
TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
LOCKFILE_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "npm-shrinkwrap.json",
}
ROOT_SHARED_NAMES = {
    "package.json",
    "pnpm-workspace.yaml",
    "lerna.json",
    "nx.json",
    "turbo.json",
    "rush.json",
}

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")

# A generated config beside the one it extends, under a fresh name: `include`
# and `${configDir}` resolve from the same directory, and the leading dot keeps
# it out of `*` globs.
NO_REFERENCES_PREFIX = ".scip-norefs."
_CONFIG_DIR = "${configdir}"
_GLOB_CHARS = re.compile(r"[*?]")
# The `exports` conditions TypeScript resolves an `extends` entry's package under, a
# CommonJS lookup with types. A `types@<range>` key applies when TypeScript's version is in
# the range, which the harness does not test: its target counts, and the config a project
# extends is unknown while it could come first (`_extended_place`).
_CONFIG_CONDITIONS = frozenset({"require", "types", "node", "default"})
# The targets a config lookup reads the `.json` file beside, in place of the target.
_CONFIG_BESIDE = (".d.ts", ".ts", ".js")
# The endings a `typesVersions` target names a file by, which TypeScript tries as it is.
# It tests the target as written, so one ending in `/` names none.
_EXTENSIONS = (".json", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
# The path segments TypeScript rejects in an `exports` target after its leading `./`, and
# in the part of the subpath a star or a folder key fills in.
_UNEXPORTABLE = frozenset({".", "..", "node_modules"})
# The `imports` targets other than `./` ones that TypeScript resolves nothing for: one that
# starts with `../` or is rooted (`isRootedDiskPath`). It resolves any other as a module.
_NO_MODULE = re.compile(r"\.\./|[/\\]|[A-Za-z]:([/\\]|$)")
# A TypeScript suffix, a declaration's `.d.ts`, `.d.mts` or `.d.cts` whole: tsc names
# `view.ts`, `view.tsx` and `view.d.ts` alike when a wildcard keeps one file of a name,
# `view.d.tsx` like `view.d.d.ts`, and `view.D.ts` like `view.D.tsx`, since it reads a
# declaration's suffix in lower case only.
_TS_NAME = re.compile(
    r"((?-i:\.d\.(ts|mts|cts))|\.(ts|tsx|mts|cts|js|jsx|mjs|cjs))$", re.IGNORECASE
)


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments without treating text inside strings as comments."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\n\r":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _decoded(data: bytes) -> str:
    """A file's bytes as TypeScript's `sys.readFile` reads a config or a `package.json`: a
    UTF-16 byte order mark, big- or little-endian, selects that encoding, a UTF-8 one is
    dropped, and the rest is UTF-8, a byte that is none read as U+FFFD, as Node decodes
    it."""
    if data[:2] in (b"\xfe\xff", b"\xff\xfe"):
        codec = "utf-16-be" if data[:2] == b"\xfe\xff" else "utf-16-le"
        # Node drops an odd last byte and keeps an unpaired surrogate, as a JavaScript
        # string does.
        return data[2 : len(data) & ~1].decode(codec, "surrogatepass")
    return data.removeprefix(b"\xef\xbb\xbf").decode("utf-8", "replace")


def load_tsconfig(path: Path, raw: bytes | None = None) -> dict:
    """The JSON object in the file at `path`, or in `raw`, the file's bytes at a commit,
    read as TypeScript reads it (`_decoded`), with comments and trailing commas."""
    text = _decoded(path.read_bytes() if raw is None else raw)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        stripped = _TRAILING_COMMA.sub(r"\1", strip_jsonc(text))
        data = json.loads(stripped)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def is_umbrella_tsconfig(data: dict) -> bool:
    references = data.get("references")
    if not isinstance(references, list) or not references:
        return False
    files = data.get("files")
    include = data.get("include")
    if files == [] and include in (None, []):
        return True
    if files is None and include == []:
        return True
    return False


# not a setting: the directory paths one discovery reads one umbrella config from before
# it fails. A hub is read once per path it is reached by (`_expand_references`), once in
# a tree without links; a directory link back into its own directory reads it 41 times,
# and two such links give 2^40 paths before the kernel's link limit ends them, which tsc
# 5.9.3 does not finish walking either.
MAX_HUB_READINGS = 10_000


class DiscoveryUnbounded(RuntimeError):
    """Discovery read one umbrella config from more directory paths than
    `MAX_HUB_READINGS`: the pass fails instead of indexing a member list cut short."""


def _reference_path(entry: object) -> str | None:
    """The path a `references` entry names, a backslash in it a `/`, as TypeScript reads
    it."""
    if isinstance(entry, dict):
        entry = entry.get("path")
    return entry.replace("\\", "/") if isinstance(entry, str) else None


def discover_umbrella_projects(
    checkout: Path, tsconfig: Path | None = None, hubs: set[Path] | None = None
) -> list[str]:
    """Member project directories or explicit tsconfig paths of an umbrella
    root, or an empty list if the root tsconfig is a regular project. `hubs`
    collects the umbrella configs the members were read from, the root's and
    each nested one's, at each path a reference named them by."""
    checkout = checkout.resolve()
    root = tsconfig or (checkout / "tsconfig.json")
    if not root.is_file():
        return []
    try:
        data = load_tsconfig(root)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    if not is_umbrella_tsconfig(data):
        return []
    # one entry per member, the first reading's: hubs reached by several paths, or two
    # hubs, can name one member
    return list(dict.fromkeys(_expand_references(checkout, root, data, seen={}, hubs=hubs)))


def umbrella_configs(checkout: Path) -> frozenset[str]:
    """The checkout-relative names of the umbrella configs the member list is read from
    (`discover_umbrella_projects`): the root tsconfig.json when it is one, and each nested
    one a reference reaches, under each name git can report a change of it by
    (`_reported_names`), a link on the way included. No member owns a nested one, and
    editing one, or retargeting a link to one, can add a member or drop one, whose files
    then no member owns."""
    hubs: set[Path] = set()
    discover_umbrella_projects(checkout, hubs=hubs)
    root = checkout.resolve()
    return frozenset(name for hub in hubs for name in _reported_names(hub, root, root))


# not a setting: the largest blob a config is read from at a window's base. A config is
# a few KB, though a valid one with thousands of `paths` entries can be larger; one past
# this is not read and counts as a hub (`hubs_at`), so the full set rebuilds
_BASE_CONFIG_LIMIT = 1 << 20


def hubs_at(
    checkout: Path, commit: str, paths: Iterable[str], projects: Iterable[str] = ()
) -> set[str]:
    """Of `paths`, the names that held an umbrella config at `commit`, or a link a hub's
    path can pass through: one named as a config (`.json`), or one that does not lead to
    a regular file there (`_resolved`). A hub that turns into a project, by an edit or a
    link's retarget, drops the members it named, and a member that does not run can own
    their files then (one whose directory holds theirs); no hub at the head names the
    change (`umbrella_configs`). Such a link to anything else counts too: the full set
    rebuilds where a narrower one would do. A file is read only by a name a project's
    config has, a tsconfig, a jsconfig or the own config of one of `projects`
    (`_member_stop_config`), or by one a `.json` link leads to, one at a time and up to
    the read limit; one past it counts, unread. A hub of another name that turned into
    a project is that project's own config at the head, and one no reference reaches
    there left the member list through a change to the config that named it, which keeps
    the full set itself; so a JSON file of a hub's shape, or one past the limit, that no
    reference reaches, such as a fixture, is not read."""
    wanted = {posix_path(p) for p in paths if not is_typescript_path(p)}
    if not wanted:
        return set()
    tree = _tree_at(checkout, commit, wanted)
    targets = dict(_read_blobs(checkout, list(tree.links.values())))
    links = {name: targets[oid].decode("utf-8", "replace") for name, oid in tree.links.items()}
    held = {
        name
        for name in links.keys() & wanted
        if name.endswith(".json") or _resolved(name, links) not in tree.files
    }
    linked = {_resolved(name, links) for name in links if name.endswith(".json")}
    stops = {_member_stop_config(project) for project in projects}
    configs = {
        oid: [n for n in names if _config_named(n) or n in stops or n in linked]
        for oid, names in tree.asked.items()
    }
    asked = {oid: names for oid, names in configs.items() if names}
    sizes = _sizes_at(checkout, list(asked))
    readable = [oid for oid in asked if sizes[oid] <= _BASE_CONFIG_LIMIT]
    held.update(n for oid, names in asked.items() if sizes[oid] > _BASE_CONFIG_LIMIT for n in names)
    for oid, data in _read_blobs(checkout, readable):
        names = asked[oid]
        try:
            config = load_tsconfig(Path(names[0]), data)
        except (ValueError, RecursionError):  # no JSON object, or one nested too deep
            continue
        if is_umbrella_tsconfig(config):
            held.update(names)
    return held


class _Tree(NamedTuple):
    """A commit's tree as `hubs_at` reads it."""

    files: frozenset[str]  # every regular file, read only when an asked name is a link
    links: dict[str, bytes]  # every link, by name: its blob, the name it holds
    asked: dict[bytes, list[str]]  # the blob of an asked regular file -> its asked names


def _tree_at(checkout: Path, commit: str, asked: set[str]) -> _Tree:
    """`commit`'s links and the blobs of its `asked` regular files (`git ls-tree`), and its
    regular files when an asked name is a link, the one case that reads them. A name that
    is not UTF-8 is left out: no window lists it (`_read_lines`)."""
    listed = _git_out(checkout, "ls-tree", "-r", "-z", "--full-tree", commit)
    links: dict[str, bytes] = {}
    found: dict[bytes, list[str]] = {}
    for mode, kind, oid, name in _entries(listed):
        if mode == b"120000":
            links[name] = oid
        elif kind == b"blob" and name in asked:
            found.setdefault(oid, []).append(name)
    files: frozenset[str] = frozenset()
    if asked & links.keys():
        regular = (
            n for mode, kind, _, n in _entries(listed) if kind == b"blob" and mode != b"120000"
        )
        files = frozenset(regular)
    return _Tree(files, links, found)


def _entries(listed: bytes) -> Iterator[tuple[bytes, bytes, bytes, str]]:
    """(mode, type, object id, name) of each `git ls-tree -z` record whose name is UTF-8."""
    for record in filter(None, listed.split(b"\0")):
        meta, _, raw = record.partition(b"\t")
        try:
            name = raw.decode()
        except UnicodeDecodeError:
            continue
        mode, kind, oid = meta.split()
        yield mode, kind, oid, name


def _sizes_at(checkout: Path, oids: list[bytes]) -> dict[bytes, int]:
    """Each blob's size, through one `git cat-file --batch-check`, which reads no blob."""
    if not oids:
        return {}
    out = _git_out(checkout, "cat-file", "--batch-check", stdin=b"".join(o + b"\n" for o in oids))
    return {oid: int(line.split()[2]) for oid, line in zip(oids, out.splitlines(), strict=True)}


def _read_blobs(checkout: Path, oids: list[bytes]) -> Iterator[tuple[bytes, bytes]]:
    """(object id, bytes) of each blob, one at a time through one `git cat-file --batch`,
    so a window's files are never held at once; `_tree_at` listed them. One git cannot
    read raises `CalledProcessError`."""
    if not oids:
        return
    args = ["git", "-C", str(checkout), "cat-file", "--batch"]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
        assert git.stdin is not None and git.stdout is not None
        for oid in dict.fromkeys(oids):
            git.stdin.write(oid + b"\n")
            git.stdin.flush()
            header = git.stdout.readline().split()  # "<oid> blob <size>"
            if len(header) != 3:
                raise subprocess.CalledProcessError(1, args, stderr=b"no blob " + oid)
            size = int(header[2])
            data = git.stdout.read(size)
            git.stdout.read(1)  # the newline after the body
            yield oid, data
        git.stdin.close()


def _resolved(name: str, links: dict[str, str]) -> str | None:
    """The tree path the link `name` leads to, as the kernel resolves it from the link's
    directory: each link on the way is followed from its own directory, a `..` leaves
    the directory walked into, and 40 links in one lookup end it. None for an absolute
    target, one that leaves the tree, or a lookup past 40 links. Git tracks no file past
    a link, so the link's own directory holds none on its path."""
    walked: list[str] = []
    todo = name.split("/")
    hops = 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not walked:
                return None
            walked.pop()
            continue
        walked.append(part)
        target = links.get("/".join(walked))
        if target is None:
            continue
        hops += 1
        if hops > 40 or target.startswith("/"):
            return None
        walked.pop()
        todo = target.split("/") + todo
    return "/".join(walked)


def _git_out(checkout: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """git's output in the checkout; a failure raises `CalledProcessError` with git's
    stderr, which `filter` prints."""
    return subprocess.run(
        ["git", "-C", str(checkout), *args], input=stdin, capture_output=True, check=True
    ).stdout


def _expand_references(
    checkout: Path,
    tsconfig: Path,
    data: dict,
    seen: dict[Path, set[Path]],
    hubs: set[Path] | None,
) -> list[str]:
    checkout = checkout.resolve()
    if hubs is not None:
        hubs.add(tsconfig)  # a link on the path a reference named it by moves it too
    # tsc 5.9.3 reads a config's references from the path it reached the config by, with
    # `..` collapsed before a link on the way resolves, so discovery reads a config once
    # per directory path it reaches it in: a directory link beside the path it names reads
    # the hub twice, and `../a` names a different member from each.
    # `os.path.realpath`, not `Path.resolve`, which raises on a link loop.
    base = tsconfig.parent
    read = seen.setdefault(Path(os.path.realpath(tsconfig)), set())
    if base in read:
        return []
    if len(read) >= MAX_HUB_READINGS:
        raise DiscoveryUnbounded(
            f"an umbrella config read from more than {MAX_HUB_READINGS} directory paths, "
            f"the last {base}: links that lead back to its directory make each path to it "
            "a new reading"
        )
    read.add(base)
    out: list[str] = []
    for entry in data.get("references") or []:
        rel = _reference_path(entry)
        if not rel:
            continue
        path = Path(os.path.normpath(base / rel))
        target = Path(os.path.realpath(path))
        if rel.endswith(".json") and target.is_file():
            # by its own name, as tsc builds the files beside it, not beside a link's target
            named, member_tsconfig = path, target
            project = Path(os.path.realpath(path.parent)) / path.name
        else:
            # the directory a file is in, else the one named, a missing one too, which
            # still names a project the harness can skip
            project = target.parent if target.is_file() else target
            member_tsconfig = project / "tsconfig.json"
            named = member_tsconfig if target.is_file() else path / "tsconfig.json"
        if member_tsconfig.is_file():
            try:
                member = load_tsconfig(member_tsconfig)
            except (OSError, ValueError, json.JSONDecodeError):
                member = {}
            if is_umbrella_tsconfig(member):
                # tsc reads the hub by the name it reached it by, which the kernel opens
                # only within the links one lookup follows: a directory-link loop ends
                # there, as tsc's walk does (TS5083)
                if os.path.isfile(named):
                    out.extend(_expand_references(checkout, named, member, seen, hubs))
                continue
        try:
            rel_proj = str(project.relative_to(checkout))
        except ValueError:
            continue
        if rel_proj in (".", ""):
            continue
        out.append(rel_proj)  # once per member: `discover_umbrella_projects`
    return out


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False


def _indexer_config(checkout: Path, root: str) -> Path:
    """The tsconfig scip-typescript reads for a project argument, as its
    `indexSingleProject` resolves it: a directory's tsconfig.json, else the path."""
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _declares_no_files(data: dict[str, Any]) -> bool:
    files = data.get("files")
    include = data.get("include")
    return (files == [] and include in (None, [])) or (files is None and include == [])


def _walk_references(checkout: Path, root: str, seen: set[str]) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. A reference is the absolute path it names."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    if not config.is_file():
        return
    try:
        data: dict[str, Any] | None = load_tsconfig(config)
    except (OSError, ValueError):
        data = None  # the indexer fails on it, as it does inside a member's process
    references = []
    for entry in (data or {}).get("references") or []:
        rel = _reference_path(entry)
        if rel:
            references.append(os.path.normpath(os.path.join(config.parent, rel)))
    for reference in references:
        yield from _walk_references(checkout, reference, seen)
    if data is None or not _declares_no_files(data):
        yield root, bool(references)


def _extends_candidates(config: Path, spec: str, *, ranged: bool = True) -> tuple[list[Path], int]:
    """The files an `extends` entry can name, in the order TypeScript tries them, and how
    many of them, from the first, it reads where it finds them; it reads the first that
    exists. A backslash in the entry is a `/`.

    1. A path (`_names_a_file`): the path, then with `.json` added unless it has that
       ending.
    2. `.` or `..`: the directory, read as a package's (`_in_directory`).
    3. A package name: the files the `imports` of the package `config` lies in map an
       entry that starts with `#` to (`_imported`), then the files that package's
       `exports` map the entry to, when it starts with its name (`_own_package`), in two
       passes: the `.json` file beside each `.js`, `.ts` or `.d.ts` target, then every
       target (`_exported`); then, unless the entry holds a `:`, which TypeScript takes
       for a URL, in each node_modules up the tree, the files the package's `exports` map
       its subpath to when it has them (`_exported`; without `ranged`, none under a
       `types@` key), else the path, with the package's `tsconfig` field and
       `typesVersions` (`_unexported`). TypeScript reads one it finds under node_modules
       at its real path (`_read_at`).

    A bare `imports` target, which TypeScript resolves as a module, is not followed
    (`_unfollowed`)."""
    spec = spec.replace("\\", "/")
    if _names_a_file(spec):
        path = Path(os.path.normpath(os.path.join(config.parent, spec)))
        files = [path] if spec.endswith(".json") else [path, Path(f"{path}.json")]
        return files, len(files)
    if spec in (".", ".."):
        directory = Path(os.path.normpath(config.parent / spec))
        files = _in_directory(directory, _manifest(directory), ranged, True)
        return files, len(files)
    candidates, _ = _imported(config, spec, ranged)
    if own := _own_package(config, spec):
        exports = _manifest(own[0]).get("exports")
        if exports not in (None, False, ""):
            # TypeScript resolves a self-reference twice, by the TypeScript and declaration
            # extensions first, which a config lookup asks for none of, yet that pass reads
            # the `.json` file beside a `.js`, `.ts` or `.d.ts` target
            # (`loadModuleFromSelfNameReference`, `tryAddingExtensions`).
            candidates += _exported(*own, exports, ranged, json_targets=False)
            candidates += _exported(*own, exports, ranged)
    in_place = len(candidates)
    if ":" in spec:
        return candidates, in_place
    name, subpath = _package_name(spec)
    for parent in (config.parent, *config.parent.parents):
        package = parent / "node_modules" / name
        manifest = _manifest(package)
        exports = manifest.get("exports")
        if exports not in (None, False, ""):  # TypeScript resolves through it alone
            candidates += _exported(package, subpath, exports, ranged)
            continue
        candidates += _unexported(package, subpath, manifest, ranged, folder=spec.endswith("/"))
    return candidates, in_place


def _names_a_file(spec: str) -> bool:
    """Whether TypeScript reads an `extends` entry as the path of a file: a rooted one, or
    one that starts with `./` or `../`. Any other is a module name, a directory for `.`
    and `..`, else a package, a leading dot or not."""
    return os.path.isabs(spec) or spec.startswith(("./", "../"))


def _own_package(config: Path, spec: str) -> tuple[Path, str] | None:
    """The directory of the package `config` lies in, the one of its nearest
    `package.json`, and the subpath of `spec` in it, when `spec` starts with that
    package's `name`, which TypeScript resolves through the package's own `exports`
    before it looks under node_modules (`loadModuleFromSelfNameReference`). None
    otherwise."""
    scope = _scope(config)
    name = _manifest(scope).get("name") if scope else None
    if scope is None or not isinstance(name, str):
        return None
    # TypeScript compares their segments (`getPathComponents`), which drops a last empty one
    parts, own = (s.removesuffix("/").split("/") if s else [] for s in (spec, name))
    return (scope, "/".join(parts[len(own) :])) if parts[: len(own)] == own else None


def _scope(config: Path) -> Path | None:
    """The directory of the package `config` lies in, the one of its nearest
    `package.json` (`_scope_manifests`)."""
    manifest = _scope_manifests(config)[-1]
    return manifest.parent if os.path.isfile(manifest) else None


def _scope_manifests(config: Path) -> list[Path]:
    """The `package.json` files TypeScript looks for to find the package `config` lies in
    (`getPackageScopeForPath`), in its order: one in each directory from that of `config`
    up, to the first that exists, or to the root when none does. Creating one before that
    one, or deleting it, moves the package."""
    found: list[Path] = []
    for directory in config.parents:
        found.append(directory / "package.json")
        if os.path.isfile(found[-1]):
            break
    return found


def _imported(config: Path, spec: str, ranged: bool) -> tuple[list[Path], list[str]]:
    """The configs the `imports` of the package `config` lies in (`_scope`) map an entry
    that starts with `#` to (`_looked_up`), and the bare targets it maps the entry to,
    which TypeScript resolves as a module from that package's directory and the walk does
    not follow: those that start with no `./` and that TypeScript does not reject
    (`_NO_MODULE`). None for `#` and an entry that starts with `#/`, and none when the
    package's `imports` is no object. When none of them resolves, TypeScript goes on to
    the package's own `exports` and to node_modules."""
    if not spec.startswith("#") or spec == "#" or spec.startswith("#/"):
        return [], []
    scope = _scope(config)
    imports = _manifest(scope).get("imports") if scope is not None else None
    if scope is None or not isinstance(imports, dict):
        return [], []
    configs, others = _looked_up(scope, spec, imports, ranged)
    return configs, [t for t in others if not _NO_MODULE.match(t)]


def _unfollowed(config: Path, spec: str) -> list[str]:
    """The bare `imports` targets an `extends` entry maps to under any condition
    (`_imported`). TypeScript resolves one as a module, to a file the walk does not
    follow; one counts even after a target that exists, which TypeScript reads first."""
    return _imported(config, spec.replace("\\", "/"), ranged=True)[1]


def _unexported(
    package: Path, subpath: str, manifest: dict[str, Any], ranged: bool, *, folder: bool
) -> list[Path]:
    """The configs TypeScript tries for an `extends` entry of a package whose `exports`
    is missing, null, false or empty, in its order: the files the package's `typesVersions`
    maps the subpath to (`_versioned`), then the path, `..` resolved by name as TypeScript
    does, as a file (`_as_file`), or the file `.json` in it for an entry that ends in `/`
    (`folder`), whose separator TypeScript keeps, then the directory the path names, with
    the `tsconfig` field of its own `package.json` (`_in_directory`). A subpath reads a
    `package.json` of its own, instead of the package's and with no subpath mapped, only
    when the package's manifest holds no `exports` field at all. A `typesVersions` key
    that matches ends the list."""
    base = Path(os.path.normpath(package / subpath)) if subpath else package
    own = not subpath or ("exports" not in manifest and os.path.isfile(base / "package.json"))
    candidates: list[Path] = []
    if not own:
        mapped, final = _versioned(package, subpath, manifest, ranged, root=manifest)
        if final:
            return mapped
        candidates += mapped
    candidates += [base / ".json"] if folder else _as_file(base)
    return candidates + _in_directory(base, _manifest(base) if own else manifest, ranged, own)


def _in_directory(
    directory: Path, manifest: dict[str, Any], ranged: bool, field: bool
) -> list[Path]:
    """The configs TypeScript tries in `directory` as a directory, in its order: the files
    the `typesVersions` of `manifest` maps the path the `tsconfig` field of the
    directory's `package.json` names to (with `field`; `""` when it names the directory),
    else `tsconfig`, when that path lies in the directory (`_versioned`), then the files
    TypeScript tries for that path (`_package_config`), then the directory's
    tsconfig.json. A `typesVersions` key that matches ends the list."""
    config = _package_config(directory) if field else None
    index, files = config or (directory / "tsconfig", [])
    found: list[Path] = []
    if index.is_relative_to(directory):
        module = "" if index == directory else index.relative_to(directory).as_posix()
        mapped, final = _versioned(directory, module, manifest, ranged)
        if final:
            return mapped
        found += mapped
    return [*found, *files, directory / "tsconfig.json"]


def _versioned(
    directory: Path,
    module: str,
    manifest: dict[str, Any],
    ranged: bool,
    *,
    root: dict[str, Any] | None = None,
) -> tuple[list[Path], bool]:
    """The configs the `typesVersions` of `manifest` maps `module` to in `directory`, in the
    order TypeScript tries them (`_substituted`, which applies `root` in a target's
    directory), and whether they are all it tries. TypeScript takes the map of the first
    version range that holds its own version, reads the path itself when no key of that
    map matches `module` (`_mapped`), and fails a lookup that finds none of a matched
    key's targets. Only `*` holds every version, and the harness does not test the
    others: a range before `*` may hold TypeScript's version, so with `ranged` the targets
    of every map up to `*` count and none ends the lookup, and without it the first range
    maps nothing."""
    versions = manifest.get("typesVersions")
    found: list[Path] = []
    for i, key in enumerate(_in_js_order(versions) if isinstance(versions, dict) else ()):
        if key != "*" and not ranged:
            return found, False
        paths = versions[key]
        targets = _mapped(paths, module) if isinstance(paths, dict) else None
        for pattern, target in targets or []:
            found += _substituted(directory, pattern, target, root, ranged)
        if key == "*":
            return found, i == 0 and targets is not None
    return found, False


def _as_file(path: Path) -> list[Path]:
    """The files TypeScript's config lookup tries for `path` as a file (`loadModuleFromFile`):
    the path itself when it ends in `.json`, the `.json` file beside one ending in `.js`,
    `.ts` or `.d.ts` (`_CONFIG_BESIDE`), and the path with `.json` added, `/.json` for the
    root; never a path with no such ending as it is."""
    files = [path] if path.name.endswith(".json") else []
    if ending := next((e for e in _CONFIG_BESIDE if path.name.endswith(e)), ""):
        files.append(path.with_name(path.name.removesuffix(ending) + ".json"))
    return [*files, Path(f"{path}.json")]


def _in_js_order(keys: Iterable[str]) -> list[str]:
    """`keys` in the order JavaScript visits an object's own keys: those that name an
    array index (a decimal with no leading zero below 2**32 - 1) ascending, then the others
    as written."""
    keys = list(keys)
    index = [k for k in keys if k.isdecimal() and str(int(k)) == k and int(k) < 2**32 - 1]
    return sorted(index, key=int) + [k for k in keys if k not in index]


def _mapped(paths: dict[str, Any], module: str) -> list[tuple[str, str]] | None:
    """The targets of the `typesVersions` key TypeScript matches `module` to
    (`matchPatternOrExact`), each as written and with its star filled in with the part of
    `module` the key's star stands for, left as written when that part is empty, as
    TypeScript's `matchedStar ?` does: a key without a star that is `module`, else the
    first of the patterns of one star whose part before it is longest. None when no key
    matches, and when the key `""` matches, which TypeScript reads as no match."""
    star = ""
    if "*" not in module and module in paths:
        if not module:
            return None
        key = module
    else:
        fitting = [
            k
            for k in paths
            if k.count("*") == 1
            and len(module) >= len(k) - 1
            and module.startswith(k.partition("*")[0])
            and module.endswith(k.partition("*")[2])
        ]
        if not fitting:
            return None
        key = max(fitting, key=lambda k: k.index("*"))
        head, _, tail = key.partition("*")
        star = module[len(head) : len(module) - len(tail)]
    targets = paths[key] if isinstance(paths[key], list) else []
    return [(t, t.replace("*", star, 1) if star else t) for t in targets if isinstance(t, str)]


def _substituted(
    directory: Path, pattern: str, target: str, root: dict[str, Any] | None, ranged: bool
) -> list[Path]:
    """The files TypeScript tries for one `typesVersions` target in `directory`, `pattern`
    as the map writes it and `target` with its star filled in: the target itself when the
    pattern ends in a file extension (`_EXTENSIONS`), then the rest by the map's loader.
    A directory's map reads a target as a `tsconfig` field: as a file (`_as_file`) unless
    it ends in `/` or names the root, then its tsconfig.json. A subpath's map, whose
    manifest is `root`, reads a target ending in `/` as the file `.json` in it, and any
    other, the root included, as a file (`_as_file`), then the directory it names with the
    map of `root` (`_in_directory`), and the `tsconfig` field of `root` only in the
    package's own directory, which a target ending in `/` never names, as TypeScript keeps
    the separator. A backslash in `target` is a `/`, as TypeScript joins it to a path."""
    target = target.replace("\\", "/")
    path = Path(os.path.normpath(directory / target))
    files = [path] if pattern.endswith(_EXTENSIONS) else []
    folder = target.endswith("/")
    if root is None:
        as_file = [] if folder or path == path.parent else _as_file(path)
        return [*files, *as_file, path / "tsconfig.json"]
    files += [path / ".json"] if folder else _as_file(path)
    return files + _in_directory(path, root, ranged, path == directory and not folder)


def _package_name(spec: str) -> tuple[str, str]:
    """The package a bare `extends` entry names and the subpath in it: `@org/config/base`
    is `@org/config` and `base`."""
    parts = spec.split("/")
    split = 2 if spec.startswith("@") else 1
    return "/".join(parts[:split]), "/".join(parts[split:])


def _manifest(package: Path) -> dict[str, Any]:
    """The `package.json` in `package`, read as TypeScript reads a config
    (`load_tsconfig`), {} when it is missing, unreadable or not an object."""
    try:
        return load_tsconfig(package / "package.json")
    except (OSError, ValueError):
        return {}


def _exported(
    package: Path, subpath: str, exports: object, ranged: bool, *, json_targets: bool = True
) -> list[Path]:
    """The configs the `exports` of the package in `package` maps `subpath` to
    (`_looked_up`, with `json_targets`), by the key `./` and the subpath, or `.` for none;
    a target, or the conditions of the package's root, stands for an object that maps `.`
    to it."""
    key = f"./{subpath}" if subpath else "."
    if not isinstance(exports, dict) or not any(str(k).startswith(".") for k in exports):
        exports = {".": exports}
    return _looked_up(package, key, exports, ranged, json_targets=json_targets)[0]


def _looked_up(
    package: Path, key: str, table: dict[str, Any], ranged: bool, *, json_targets: bool = True
) -> tuple[list[Path], list[str]]:
    """The configs the `exports` or `imports` object `table` of the package in `package`
    maps `key` to, in the order TypeScript tries them (`_targets`): a JSON target itself,
    and the `.json` file beside a `.js`, `.ts` or `.d.ts` one (`_CONFIG_BESIDE`), once the
    star of a pattern, or the end of a folder key's target (one ending in `/`), stands for
    the rest of the key; a target of another kind names none, nor does one TypeScript
    rejects, with a segment of `_UNEXPORTABLE` after its `./` or in the part of the key it
    is filled with. A key that is `key` wins, even one that maps it to null, which names
    none; then the pattern or folder key with the longest part before the star, or the
    longest folder key, a pattern before a folder key of that length (`_key_order`).
    Then the targets that start with no `./`, as written, which only an `imports` field
    can resolve (`_imported`). Without `json_targets`, as in the first pass of a lookup
    through the package's own `exports` (`_extends_candidates`), a JSON target names
    none."""
    exact = key in table and "*" not in key and not key.endswith("/")
    entry, star, rest = table.get(key) if exact else None, None, ""
    expanding = sorted(
        (str(k) for k in table if str(k).count("*") == 1 or str(k).endswith("/")),
        key=_key_order,
    )
    for pattern in [] if exact else expanding:
        head, asterisk, tail = pattern.partition("*")
        if not asterisk and key.startswith(head):  # a folder key: its target, then the rest
            entry, rest = table[pattern], key[len(head) :]
            break
        fits = key.startswith(head) and key.endswith(tail) and len(key) >= len(head) + len(tail)
        if asterisk and fits:
            entry, star = table[pattern], key[len(head) : len(key) - len(tail)]
            break
    filled = (rest if star is None else star).split("/")
    configs, others = [], []
    for written in _targets(entry, ranged):
        target = written.replace("\\", "/")  # as TypeScript joins it to the package's path
        if rest and not target.endswith("/"):
            continue
        if not written.startswith("./"):
            others.append(written)
            continue
        if _UNEXPORTABLE.intersection([*target.split("/")[1:], *filled]):
            continue
        target = target + rest if star is None else target.replace("*", star)
        if json_targets and target.endswith(".json"):
            configs.append(target)
        elif ending := next((e for e in _CONFIG_BESIDE if target.endswith(e)), ""):
            configs.append(target.removesuffix(ending) + ".json")
    return [Path(os.path.normpath(package / c)) for c in configs], others


def _key_order(key: str) -> tuple[int, bool, int]:
    """TypeScript's order of the `exports` or `imports` keys that expand
    (`comparePatternKeys`): the longer part before the star, or the longer folder key,
    first; a pattern before a folder key of that length; then the longer key."""
    star = key.find("*")
    return (-(len(key) if star == -1 else star + 1), star == -1, -len(key))


def _targets(entry: object, ranged: bool) -> list[str]:
    """The targets an `exports` or `imports` entry holds, in the order TypeScript tries
    them, the next when one does not resolve: through its lists, and the conditions a
    config lookup resolves under (`_CONFIG_CONDITIONS`), in their order; with `ranged`, a
    `types@` key too."""
    if isinstance(entry, str):
        return [entry]
    if isinstance(entry, list):
        return [t for e in entry for t in _targets(e, ranged)]
    if isinstance(entry, dict):
        return [
            t
            for key, e in entry.items()
            if key in _CONFIG_CONDITIONS or (ranged and key.startswith("types@"))
            for t in _targets(e, ranged)
        ]
    return []


def _package_config(package: Path) -> tuple[Path, list[Path]] | None:
    """The path the `tsconfig` field of the `package.json` in `package` names, and the
    files TypeScript tries for it, in its order: the path as a file (`_as_file`), unless
    the field ends in `/` or names the root, then the tsconfig.json in it. None when the
    manifest holds no such field or cannot be read."""
    field = _manifest(package).get("tsconfig")
    if not isinstance(field, str) or not field:
        return None
    field = field.replace("\\", "/")
    path = Path(os.path.normpath(package / field))
    as_file = [] if field.endswith("/") or path == path.parent else _as_file(path)
    return path, [*as_file, path / "tsconfig.json"]


def _extended_place(config: Path, spec: str) -> tuple[Path, int] | None:
    """The file an `extends` entry names, found as TypeScript finds a relative path or a
    config under node_modules, and how many of the entry's candidates
    (`_extends_candidates`) count for it: those through the place of the first that
    exists without a range. None otherwise, and when a config that a range of TypeScript
    versions picks, which this does not test, would come first: one an `exports` key for
    the range names (`types@`), or one a `typesVersions` range before `*` maps the entry
    to, or the path itself, which such a range that maps nothing reads. A range's target
    can be that file too, ahead of a range that names another between them (`types@>=6.0`
    and `default` the one, `types@>=5.0` the other): the candidates without a range are
    placed among all of them as late as they fit, so the one read is the fallback's own,
    and every file before it that exists, other than it, could come first."""
    candidates, _ = _extends_candidates(config, spec)
    unranged, _ = _extends_candidates(config, spec, ranged=False)
    places: list[int] = []
    at = len(candidates)
    for path in reversed(unranged):
        at = next((i for i in range(at - 1, -1, -1) if candidates[i] == path), -1)
        if at < 0:
            return None
        places.append(at)
    # Not `Path.is_file`, which raises on a stat error such as ENAMETOOLONG: TypeScript
    # reads any as no file.
    pairs = zip(unranged, reversed(places), strict=True)
    found = next(((path, at) for path, at in pairs if os.path.isfile(path)), None)
    if found is None:
        return None
    path, at = found
    if any(other != path and os.path.isfile(other) for other in candidates[:at]):
        return None
    return path, at + 1


def _files_stay_in(config: Path, directory: Path, seen: set[Path] | None = None) -> bool:
    """Whether every `files` and `include` entry of `config` and the configs it
    extends lies in `directory`, so every document the project emits does. A backslash
    in an entry is a `/`, as TypeScript reads it.
    False when an extended config cannot be found or read."""
    seen = set() if seen is None else seen
    if config in seen:
        return True
    seen.add(config)
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        return False
    for entry in [*(data.get("files") or []), *(data.get("include") or [])]:
        if not isinstance(entry, str):
            return False
        entry = entry.replace("\\", "/")
        if entry.lower().startswith(_CONFIG_DIR):
            entry = str(directory) + entry[len(_CONFIG_DIR) :]
        fixed = _GLOB_CHARS.split(entry, maxsplit=1)[0]
        path = os.path.normpath(os.path.join(config.parent, fixed))
        if path != str(directory) and not path.startswith(str(directory) + os.sep):
            return False
    extends = data.get("extends") or []
    for spec in [extends] if isinstance(extends, str) else extends:
        base = _read_extended(config, spec) if isinstance(spec, str) else None
        if base is None or not _files_stay_in(base, directory, seen):
            return False
    return True


def _read_extended(config: Path, spec: str) -> Path | None:
    """Where TypeScript reads the config an `extends` entry names (`_extended_place`,
    `_read_at`); None when it is unknown, as it is when the entry can resolve through a
    target the walk does not follow (`_unfollowed`)."""
    if (found := _extended_place(config, spec)) is None or _unfollowed(config, spec):
        return None
    _, in_place = _extends_candidates(config, spec)
    base, through = found
    return _read_at(base, linked=through > in_place)


def _read_at(path: Path, *, linked: bool) -> Path:
    """Where TypeScript reads the config it found at `path` for an `extends` entry, and
    resolves that config's own entries from: its real path when it found it under
    node_modules (`linked`), as it resolves an external library through its links, else
    `path`, one its own package's `exports` map the entry to included."""
    return Path(os.path.realpath(path)) if linked else path


def scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    return 0 if scope in (".", "") else len(scope)


def _merge_can_keep(checkout: Path, config: Path, member: str, known: list[str]) -> bool:
    """Whether the merge can keep, for `member`, a document `config`'s project
    emits. When all of them lie in the project's directory, it cannot if that
    directory is outside the member's scope, or inside a known member more
    specific than `member`: that member owns every one of them."""
    if not config.is_relative_to(checkout) or not _files_stay_in(config, config.parent):
        return True
    directory = posix_path(str(config.parent.relative_to(checkout))) or "."
    scope = project_scope(member)
    if not project_owns(member, directory) and not project_owns(directory, scope):
        return False
    return not any(
        project_owns(other, directory) and scope_specificity(other) > scope_specificity(member)
        for other in known
    )


def plan_project_runs(
    checkout: Path, targets: list[str], known: list[str] | None = None
) -> tuple[list[ProjectRun], list[tuple[int, str]]]:
    """Runs for each project in the targets' reference closures, and the merge
    order: (run index, member) for every project each member's own process
    would have indexed, in that order, so the merge keeps the same documents.
    A pair whose documents the merge would drop is left out, and a project
    left with no pair does not run. `known` is the full member set the merge
    assigns ownership over (default: the targets).

    A run is `exclusive` when it is a member's own project and the pairs name
    that member alone. A member whose tsconfig references a sibling still runs
    alone: the generated config drops the reference, and the sibling's documents
    belong to the sibling's own run, so a failure here is that member's.

    `references` is the one tsconfig field `extends` does not inherit, so the
    generated config indexes the same files with the same options. A project
    outside the checkout, or a jsconfig.json (scip-typescript adds compiler
    options by that file name), runs as it is and still follows its references.
    """
    checkout = Path(os.path.abspath(checkout))
    known = targets if known is None else known
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []
    for target in targets:
        for root, has_references in _walk_references(checkout, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(checkout, config, target, known):
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                # Only a member without references ran alone before: an empty one failed then too.
                runs.append(run._replace(own=config in member_of and not run.drop_references))
                own_config.append(config in member_of)
            merge.append((run_of[config], target))
    readers: dict[int, set[str]] = {}
    for index, member in merge:
        readers.setdefault(index, set()).add(member)
    # A member's own project read by its own merge alone is nobody else's to lose.
    for index, own_project in enumerate(own_config):
        runs[index] = runs[index]._replace(
            exclusive=own_project and len(readers.get(index, ())) == 1
        )
    return runs, merge


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_without_references(config: Path) -> Path:
    """Create a config that extends `config`, beside it under a fresh name: a
    file already in the tree is never overwritten, and the harness removes only
    the file created here."""
    fd, name = tempfile.mkstemp(
        prefix=NO_REFERENCES_PREFIX, suffix=f".{config.name}", dir=config.parent
    )
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:  # a created file must not outlive the attempt
        # fdopen that fails leaves the descriptor unowned; once it returns, the file
        # object closes it.
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(json.dumps({"extends": f"./{config.name}"}) + "\n")
    except BaseException:  # a created file must not outlive the attempt
        # The caller removes only the paths this helper returned, so a partial file
        # goes here.
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def write_plan(
    checkout: Path, targets: list[str], known: list[str] | None = None
) -> list[tuple[str, ...]]:
    """Write the generated configs and return the plan as records of fields:
    `("config", path)` for each file written, `("index", run, target, own, exclusive)`
    for each run (own is 1 for a member that ran alone before, whose empty run still
    fails the pass; exclusive is 1 for a member's own project no other member's merge
    reads, whose failure is that member's alone) and `("merge", run, member)` in merge
    order.

    A field is a path — a member directory or a generated config — so the caller writes
    them NUL-terminated: a tab or a newline in a directory's name is a byte of the path,
    not a field break, and a tab-separated plan cut `packages/li<TAB>b` at the tab."""
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    try:
        for i, run in enumerate(runs):
            target = run.target
            if run.drop_references:
                generated = _write_without_references(run.config)
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            index.append(("index", str(i), target, str(int(run.own)), str(int(run.exclusive))))
    except BaseException:
        # The caller learns of a config only from the returned plan: remove those written so far.
        for path in written:
            path.unlink(missing_ok=True)
        raise
    records.extend(index)
    records.extend(("merge", str(i), member) for i, member in merge)
    return records


def posix_path(path: str) -> str:
    """Normalize slashes and a `./` prefix; keep a leading hidden-directory dot."""
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def project_scope(project: str) -> str:
    """Directory a discovered target owns: the file's parent for an explicit tsconfig.

    A root-level file such as tsconfig.app.json owns the checkout root ('.').
    An empty scope would make project_owns reject every document, and merge
    would drop the index for the common Vite/Angular solution-style layout.
    """
    path = posix_path(project).rstrip("/")
    if path.endswith(".json"):
        parent = str(Path(path).parent)
        if parent in (".", ""):
            return "."
        return posix_path(parent)
    return path


def project_owns(project: str, relpath: str) -> bool:
    proj = project_scope(project)
    path = posix_path(relpath)
    if not proj:
        return False
    if proj == ".":
        return True
    return path == proj or path.startswith(proj + "/")


def is_typescript_path(relpath: str) -> bool:
    """A suffix of `TS_SUFFIXES` in any case, as the delta window lists the file and the
    tier's watermark vouches for it (`compiler_tiers.owns_path`)."""
    return posix_path(relpath).lower().endswith(TS_SUFFIXES)


def same_name_files(paths: Iterable[str], tracked: Iterable[str]) -> list[str]:
    """The TypeScript files of `tracked` that share a directory and a name with a
    TypeScript file of `paths`, the files a window added or deleted. An `include` wildcard
    keeps one file of a name, the first of its extension's group, so deleting `view.ts`
    gives the project back `view.tsx`, and `view.d.ts` and `view.js` beside it, and adding
    it takes them out (tsc 5.9.3 `--showConfig`). A file of another group, or one the
    project still leaves out, is in the list too: its rebuild converts it again, or
    retires it as a changed file its index lacks."""
    names = {_TS_NAME.sub("", posix_path(path)) for path in paths if is_typescript_path(path)}
    return [
        path
        for path in tracked
        if is_typescript_path(path) and _TS_NAME.sub("", posix_path(path)) in names
    ]


def is_shared_change(relpath: str) -> bool:
    path = posix_path(relpath)
    name = Path(path).name
    if name in LOCKFILE_NAMES:
        return True
    if "/" in path:
        return False
    if name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_project_config_change(relpath: str) -> bool:
    """A package manifest, lockfile, tsconfig or jsconfig that can change resolution."""
    name = Path(posix_path(relpath)).name
    return name in LOCKFILE_NAMES or name in ROOT_SHARED_NAMES or _config_named(relpath)


def _config_named(relpath: str) -> bool:
    """A tsconfig or a jsconfig, by its name."""
    name = Path(posix_path(relpath)).name
    return name.startswith(("tsconfig", "jsconfig")) and name.endswith(".json")


class ExtendedConfigs(NamedTuple):
    """The configs a project reads besides the ones `is_member_config_change` counts by
    name (`extended_configs`): their checkout-relative `names`, and whether the walk
    followed every `extends` entry. One it does not follow can name any file
    (`_unfollowed`), so a window that changes any path but a TypeScript source then
    changes a config."""

    names: frozenset[str] = frozenset()
    followed: bool = True

    def changes(self, path: str) -> bool:
        """Whether a window that changes `path` changes one of these configs."""
        path = posix_path(path)
        return path in self.names or not (self.followed or is_typescript_path(path))


# What a check without a checkout reads: no config, and every entry followed.
_NOTHING_EXTENDED = ExtendedConfigs()


def extended_configs(checkout: Path, projects: Iterable[str] = ()) -> ExtendedConfigs:
    """The checkout-relative paths of the configs a project reads besides the ones
    `is_member_config_change` counts by name (`ExtendedConfigs`): a `paths` alias in one
    moves an import as one in a tsconfig does, whatever the file is named. The walk starts
    from each tracked `tsconfig*.json` and `jsconfig*.json` and from the config of each of
    `projects` (`_indexer_config`), and follows each config's `references`
    (`_referenced_configs`) and `extends`. A config it starts from, or one a reference
    names, counts under every name it is reported by (`_reported_names`), whether the
    checkout holds it or not: TypeScript reads the file a tracked link names through it,
    the indexer indexes a project through a referenced config (`_walk_references`), and
    TypeScript reads that config to build the project that references it. A name that
    counts already, a member's own config among them, is left out, as a change to it
    selects the projects that own it, unless the references of one of `projects` reach
    it from outside that project, whose merge can keep the documents of the project it
    names (`_merge_can_keep`). The files an `extends` entry can name count up to the one
    TypeScript reads, the first that exists, through its place among them
    (`_extends_candidates`, `_extended_place`), whether the checkout holds them or not: a
    window that adds one before it, or changes or deletes it, changes the config.
    The one it reads is followed in turn, where TypeScript reads it (`_read_at`). When
    none exists, or the one read is unknown, each counts and each that exists is
    followed. A config outside the checkout, or one that cannot be read, adds nothing. An
    entry that can resolve through a bare `imports` target (`_unfollowed`) leaves the
    walk not `followed`. The walk reads each config once, then follows each project
    through the references it read (`_reached_outside`)."""
    root = checkout.resolve()
    listed = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "-z", "--"]
        + [":(glob)**/tsconfig*.json", ":(glob)**/jsconfig*.json"],
        check=True,
        capture_output=True,
    ).stdout
    tracked = [checkout / os.fsdecode(name) for name in listed.split(b"\0") if name]
    starts = {project: _indexer_config(checkout, project) for project in projects}
    members = list(starts)
    todo: list[Path] = []
    found: set[str] = set()
    seen: set[Path] = set()
    names: dict[Path, set[str]] = {}
    references: dict[Path, list[Path]] = {}
    followed = True

    def read(config: Path) -> None:
        if config not in names:
            names[config] = _reported_names(config, checkout, root)
            found.update(n for n in names[config] if not is_member_config_change(n, members))
            if os.path.isfile(config):
                todo.append(config)

    for config in [*tracked, *starts.values()]:
        read(config)
    while todo:
        config = todo.pop()
        if config in seen:
            continue
        seen.add(config)
        try:
            data = load_tsconfig(config)
        except (OSError, ValueError):
            continue
        references[config] = _referenced_configs(config, data)
        for referenced in references[config]:
            read(referenced)
        extends = data.get("extends") or []
        specs = [extends] if isinstance(extends, str) else extends
        for spec in specs if isinstance(specs, list) else []:
            if not isinstance(spec, str):
                continue
            candidates, in_place = _extends_candidates(config, spec)
            if (place := _extended_place(config, spec)) is not None:
                candidates = candidates[: place[1]]
            for path in candidates:
                found |= _reported_names(path, checkout, root)
            for manifest in _manifests_read(config, spec):
                found |= _reported_names(manifest, checkout, root)
            todo += [
                _read_at(path, linked=i >= in_place)
                for i, path in enumerate(candidates)
                if os.path.isfile(path)
            ]
            followed = followed and not _unfollowed(config, spec)
    for project, config in starts.items():
        found |= _reached_outside(project, config, names, references)
    return ExtendedConfigs(frozenset(found), followed)


def _reached_outside(
    project: str, config: Path, names: dict[Path, set[str]], references: dict[Path, list[Path]]
) -> set[str]:
    """The names of `config`, the config of `project`, and of each config its references
    reach, that lie outside `project` (`project_owns`). `names` holds each config's names,
    and `references` the configs each config's own `references` name: `extends` passes
    none on."""
    reached, todo = {config}, [config]
    while todo:
        for referenced in references.get(todo.pop(), []):
            if referenced not in reached:
                reached.add(referenced)
                todo.append(referenced)
    return {name for path in reached for name in names[path] if not project_owns(project, name)}


def _referenced_configs(config: Path, data: dict[str, Any]) -> list[Path]:
    """The configs the `references` of `config` name: the one the indexer reads for each
    (`_indexer_config`) and, where it differs, the one TypeScript reads, the path itself
    when it ends in `.json` and its `tsconfig.json` otherwise."""
    references = data.get("references")
    found: list[Path] = []
    for entry in references if isinstance(references, list) else []:
        if rel := _reference_path(entry):
            path = Path(os.path.normpath(os.path.join(config.parent, rel)))
            typescript = path if path.name.endswith(".json") else path / "tsconfig.json"
            found += [_indexer_config(config.parent, rel), typescript]
    return list(dict.fromkeys(found))


def _manifests_read(config: Path, spec: str) -> list[Path]:
    """The `package.json` files TypeScript looks for to resolve an `extends` entry that is
    no path (`_names_a_file`), as `_extends_candidates` reads the entry, whether the
    checkout holds them or not: the one in the directory `.` or `..` names; else those it
    looks for to find the package `config` lies in (`_scope_manifests`), whose `imports`,
    `name` and `exports` it reads for any such entry (`_imported`, `_own_package`), then
    under node_modules a package's own and one in the directory the entry names, `..`
    resolved by name (`_exported`, `_package_config`, `_versioned`). Creating or deleting
    one, or editing its `imports`, `name`, `exports`, `tsconfig` or `typesVersions`
    field, moves the config the entry names."""
    spec = spec.replace("\\", "/")
    if _names_a_file(spec):
        return []
    if spec in (".", ".."):
        return [Path(os.path.normpath(config.parent / spec / "package.json"))]
    found = _scope_manifests(config)
    if ":" not in spec:
        name, _ = _package_name(spec)
        parents = (config.parent, *config.parent.parents)
        found += [p / "node_modules" / d / "package.json" for p in parents for d in (name, spec)]
    return list(dict.fromkeys(Path(os.path.normpath(manifest)) for manifest in found))


def _reported_names(path: Path, checkout: Path, root: Path) -> set[str]:
    """The `root`-relative names git can report a change of the config at `path` under
    (`path` lexical, under `checkout`): its own, each symlink its resolution passes (a
    directory's on the way, its own, one a link names), the path each link names, and the
    file it resolves to. The resolution walks a name at a time, as the kernel does: a `..`
    in a link's target leaves the directory the names before it resolve to, so a link
    those pass counts. A commit that only retargets a link changes the link's name alone;
    one that deletes a link or a directory on the way changes the name of the first one
    the target lacks. A path under the checkout's real path (`root`), as a config found
    under node_modules is read at its real path (`_read_at`), walks from there. Names
    outside the checkout add nothing."""
    rest: list[str] = []
    for base in (Path(os.path.abspath(checkout)), root):
        with contextlib.suppress(ValueError):
            rest = list(Path(os.path.abspath(path)).relative_to(base).parts)
            break
    names: set[str] = set()

    def count(name: Path) -> None:
        if name.is_relative_to(root) and name != root:
            names.add(name.relative_to(root).as_posix())

    at, hops = root, 0  # `at` holds no link: the names walked so far resolved
    count(root.joinpath(*rest))
    while rest:
        name = rest.pop(0)
        if name == "..":
            at = at.parent
            continue
        step = at / name
        if os.path.islink(step):
            count(step)
            hops += 1
            if hops > 40:  # the links the kernel follows before ELOOP
                break
            target = Path(os.readlink(step))
            at = Path(target.anchor) if target.is_absolute() else at
            rest = [*target.relative_to(target.anchor).parts, *rest]
            count(Path(os.path.normpath(at.joinpath(*rest))))
            continue
        if not os.path.exists(step):
            count(step)  # deleted, or never there
            break
        at = step
    # Not `Path.resolve`: before Python 3.13 it raises on a link loop, a name TypeScript
    # passes over for the next (`_extended_place`). A NUL in the name, which no file
    # holds, raises here too.
    with contextlib.suppress(ValueError):
        if (resolved := Path(os.path.realpath(path))).is_relative_to(root):
            names.add(resolved.relative_to(root).as_posix())
    return names


def is_member_config_change(relpath: str, projects: list[str]) -> bool:
    """A change that can rebuild a member: `is_project_config_change`, or an explicit
    member's own config whatever it is named (`app/build.json`), deleted cases included:
    a deleted member config is that member's own change, and the member survives
    discovery as a phantom (a reference to a missing target is still a member). A member
    *directory* named `x.json` cannot collide: its changes ride under `x.json/`, never as
    the bare path."""
    return is_project_config_change(relpath) or posix_path(relpath) in {
        _member_stop_config(project) for project in projects
    }


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


def manifests_above(checkout: Path, projects: Iterable[str]) -> frozenset[str]:
    """The `package.json` files the checkout holds in each of `projects`' directories and
    in each directory above one but the checkout root, whose own is shared
    (`is_shared_change`)."""
    found: set[str] = set()
    for project in projects:
        scope = Path(project_scope(project))
        for directory in (scope, *scope.parents):
            name = f"{directory.as_posix()}/package.json"
            if directory != Path(".") and os.path.isfile(checkout / name):
                found.add(name)
    return frozenset(found)


def manifest_links(checkout: Path, projects: Iterable[str]) -> dict[str, frozenset[str]]:
    """The `package.json` names the filter and the config check read a change of by name,
    each tracked one and each in or above one of `projects`' directories, by each other
    name git can report a change of one under (`_reported_names`): the file a link among
    them names, and each link on the way. TypeScript reads a manifest through its links,
    so a window that changes only the file one leads to changes that manifest."""
    root = checkout.resolve()
    listed = _git_out(checkout, "ls-files", "-z", "--", ":(glob)**/package.json")
    names = {os.fsdecode(name) for name in listed.split(b"\0") if name}
    for project in projects:
        scope = Path(project_scope(project))
        names.update(f"{d.as_posix()}/package.json" for d in (scope, *scope.parents))
    links: dict[str, set[str]] = {}
    for name in map(posix_path, names):
        for other in _reported_names(checkout / name, checkout, root) - {name}:
            links.setdefault(other, set()).add(name)
    return {other: frozenset(found) for other, found in links.items()}


def _with_links(paths: list[str], links: dict[str, frozenset[str]]) -> list[str]:
    """`paths`, and the manifest each one stands for (`manifest_links`)."""
    return [*paths, *(name for p in paths for name in sorted(links.get(posix_path(p), ())))]


# The fields the workspace rewrite reads a package's aliases from (`scip_ts_paths.py`
# `workspace_packages`, `paths_for`)
_ALIAS_FIELDS = ("name", "exports", "types", "module", "main")


def _alias_fields(data: object) -> tuple[str, ...] | None:
    """A manifest's `_ALIAS_FIELDS`, each as its JSON text, None when the rewrite lists no
    package for it: no JSON object, or no name. The text keeps the order of an object's
    keys, which the rewrite reads: a condition no standard one matches takes the first
    target (`scip_ts_paths._pick`)."""
    if not isinstance(data, dict) or not isinstance(data.get("name"), str) or not data["name"]:
        return None
    return tuple(json.dumps(data.get(field)) for field in _ALIAS_FIELDS)


def _manifest_at(data: bytes) -> object:
    """A `package.json` as the rewrite reads it: JSON, a byte that is not UTF-8 replaced;
    None when it is no JSON."""
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None


def exports_moved(checkout: Path, base: str | None, paths: Iterable[str]) -> bool:
    """Whether a window that changes `paths` moves an alias the workspace rewrite writes
    into the configs of the members (`scip_ts_paths.py`): one changes, adds or deletes a
    `package.json` the rewrite reads, outside node_modules and dot-directories, whose
    name or export targets (`_ALIAS_FIELDS`) differ at `base`. The rewrite maps each
    package's name to the source of the file those name in each other member's config,
    so the window moves an import of a member whose files it does not change. Without
    `base`, or where the base holds the manifest as a link or past the read limit, each
    such `package.json` moves one."""
    wanted = {
        path
        for path in map(posix_path, paths)
        if Path(path).name == "package.json"
        and "node_modules" not in Path(path).parts
        and not any(part.startswith(".") for part in Path(path).parts[:-1])
    }
    if not wanted:
        return False
    if not base:
        return True
    tree = _tree_at(checkout, base, wanted)
    if wanted & tree.links.keys():
        return True
    sizes = _sizes_at(checkout, list(tree.asked))
    if any(size > _BASE_CONFIG_LIMIT for size in sizes.values()):
        return True
    before: dict[str, object] = {}
    for oid, data in _read_blobs(checkout, list(tree.asked)):
        before.update(dict.fromkeys(tree.asked[oid], _alias_fields(_manifest_at(data))))
    for path in wanted:
        try:
            head = _manifest_at((checkout / path).read_bytes())
        except OSError:  # deleted at the head, or no file there
            head = None
        if _alias_fields(head) != before.get(path):
            return True
    return False


def sources_moved(
    checkout: Path,
    base: str | None,
    changed: Iterable[str],
    deleted: Iterable[str],
    projects: Iterable[str] = (),
) -> bool:
    """Whether a window that changes `changed` and deletes `deleted` moves an alias the
    workspace rewrite writes into the configs of the members (`scip_ts_paths.py`) through
    a file it adds or deletes, the manifests' fields left as they are (`exports_moved`
    reads those). The rewrite maps a package's export to the first file it finds of the
    forms the export's target can have, `src/index.ts` before `src/index/index.ts` for
    `./dist/index.js`, and a pattern export to each entry of its target's source root
    (`scip_ts_paths.package_sources`), so moving `src/index.ts` to `src/index/index.ts`
    moves the import of each member that names the package, though the window changes
    none of its files. Each package of the checkout (`workspace_packages`) that a config
    the rewrite patches takes aliases of (`scip_ts_paths.received`) resolves over the
    checkout and over the base (`_FilesAtBase`), and the window moves an alias where the
    two differ. The rewrite patches the config of each of `projects`, or without them each
    package's `tsconfig.json`, so a package no other config takes the aliases of, such as
    the one package of a checkout, moves none. It reads the packages with the stub
    `package.json` the harness writes into a member that holds neither a `tsconfig.json`
    nor a `package.json` (`_stubbed`), which owns its generated config then: such a
    member `packages/lib/examples`, inside `@x/lib`, takes the aliases of `@x/lib`. A
    changed path the window's diff lists as added is an added one, and without `base`
    each changed path is. A path the window changes where a link lies at either end of it
    (`_relinked_at`), a link retargeted, added or deleted, or a file turned into a link or
    back, moves an alias where a read of the sources the rewrite takes at the head passes
    it (`_reads_through`): the files the base resolved through it are not read here. Any
    other edit adds or deletes nothing, and a file no resolution reaches, or one it reaches
    after the file it takes, moves no alias."""
    deleted = frozenset(map(posix_path, deleted))
    changed = frozenset(map(posix_path, changed))
    added = _added_at(checkout, base, changed)
    relinked = _relinked_at(checkout, base, changed | deleted)
    if not added and not deleted and not relinked:
        return False
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    rewrite = importlib.import_module("scip_ts_paths")
    root = checkout.resolve()
    packages = rewrite.workspace_packages(root)
    real = {pkg_dir for _name, pkg_dir, _data in packages}
    configs = [root / project_scope(project) for project in projects] or [
        pkg_dir for _name, pkg_dir, _data in packages if (pkg_dir / "tsconfig.json").exists()
    ]
    members = [root / posix_path(project).rstrip("/") for project in projects]
    seen = [*packages, *(("", member, {}) for member in members if _stubbed(member))]
    aliased = {
        pkg[1]: pkg
        for config in configs
        for pkg in rewrite.received(config, seen)
        if pkg[1] in real  # a stub exports nothing
    }
    if relinked and aliased:
        read = _ReadPaths()
        for name, pkg_dir, data in aliased.values():
            rewrite.package_sources(name, pkg_dir, data, read)
        if _reads_through(root, relinked, read.asked):
            return True
    at_base = _FilesAtBase(root, added, deleted)
    return any(
        rewrite.package_sources(name, pkg_dir, data)
        != rewrite.package_sources(name, pkg_dir, data, at_base)
        for name, pkg_dir, data in aliased.values()
    )


def _stubbed(member: Path) -> bool:
    """Whether the harness indexes the member directory `member` through a generated config
    beside a stub `package.json` it writes there (`index_workspace`): one that holds
    neither a `tsconfig.json` nor a `package.json`. The stub makes the member the innermost
    package holding that config, as the rewrite reads it."""
    return member.is_dir() and not any(
        (member / name).is_file() for name in ("tsconfig.json", "package.json")
    )


class _ReadPaths:
    """The checkout as it is, as `scip_ts_paths` reads it on disk, each path a read of a
    package's sources asks about kept (`asked`)."""

    def __init__(self) -> None:
        self.asked: set[Path] = set()

    def is_file(self, path: Path) -> bool:
        self.asked.add(path)
        return path.is_file()

    def is_dir(self, path: Path) -> bool:
        self.asked.add(path)
        return path.is_dir()

    def entries(self, directory: Path) -> list[tuple[str, bool]]:
        self.asked.add(directory)
        return [(entry.name, entry.is_file()) for entry in sorted(directory.iterdir())]


def _reads_through(root: Path, relinked: frozenset[str], asked: Iterable[Path]) -> bool:
    """Whether a read of the paths `asked` passes one of `relinked`: a path it asks about,
    or a name its resolution passes (`_reported_names`), is one of them, lies below one,
    or holds one, as a directory whose entries it lists."""
    names = {name for path in asked for name in _reported_names(path, root, root)}
    return any(
        n == p or n.startswith(f"{p}/") or p.startswith(f"{n}/") for p in relinked for n in names
    )


def _relinked_at(checkout: Path, base: str | None, changed: frozenset[str]) -> frozenset[str]:
    """The paths of `changed` that `git diff --raw` from `base` to the checkout's commit, the
    window's head, reports with a link at either end, by the modes of its records: a link
    retargeted in place, added or deleted, or a file turned into a link or a link into a
    file, as when a directory link gives way to a directory of that name. None without a
    base, where each changed path is an added one (`_added_at`)."""
    if not base or not changed:
        return frozenset()
    listed = _git_out(
        checkout,
        *("diff", "--raw", "-z", "--no-renames", "--diff-filter=ADMT"),
        *("--end-of-options", base, "HEAD"),
    )
    fields = listed.split(b"\0")
    # `:<old mode> <new mode> <old id> <new id> <status>`, then the path
    linked = {
        posix_path(os.fsdecode(name))
        for meta, name in zip(fields[0:-1:2], fields[1::2], strict=True)
        if b"120000" in meta.removeprefix(b":").split(b" ")[:2]
    }
    return changed & linked


def _added_at(checkout: Path, base: str | None, changed: frozenset[str]) -> frozenset[str]:
    """The paths of `changed` the window added: those `git diff` from `base` to the
    checkout's commit, the window's head, lists as added, each of them without a base."""
    if not base or not changed:
        return changed
    listed = _git_out(
        checkout,
        *("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A"),
        *("--end-of-options", base, "HEAD"),
    )
    return changed & {posix_path(os.fsdecode(name)) for name in listed.split(b"\0") if name}


def _directories(paths: Iterable[str]) -> frozenset[str]:
    """Each directory one of `paths` lies below, the checkout root's `.` among them."""
    return frozenset(d.as_posix() for path in paths for d in PurePosixPath(path).parents)


class _FilesAtBase:
    """The files the workspace rewrite reads a package's sources from
    (`scip_ts_paths.Files`) as a window's base held them: the checkout's files but those
    the window added, and the directories every file below which it added, with each file
    it deleted and each directory that one lay in. A path reads by each name git can
    report a change of it under (`_reported_names`): it reads as added or deleted where
    the window added or deleted it, a link on the way to it or the file it leads to, and a
    directory reached through a link lists what the window added or deleted below the
    link's target. A link the window retargets reads as its target at the head."""

    def __init__(self, root: Path, added: frozenset[str], deleted: frozenset[str]) -> None:
        self._root = root
        self._added = added
        self._deleted = deleted
        self._adding = _directories(added)
        self._held = _directories(deleted)

    def _names(self, path: Path) -> set[str]:
        return _reported_names(path, self._root, self._root)

    def _own(self, path: Path) -> set[str]:
        """`path`'s own names in the tree: as the rewrite reaches it, and its real path."""
        names = {posix_path(os.path.relpath(path, self._root))}
        real = Path(os.path.realpath(path))
        if real.is_relative_to(self._root):
            names.add(real.relative_to(self._root).as_posix())
        return names

    def _new(self, path: Path) -> bool:
        """Whether the base lacks `path`, which the checkout holds: one the window added, or
        a directory every file below which it added, below which it deleted none, and none
        of whose directories is empty, as git adds no empty one."""
        if self._names(path) & self._added:
            return True
        own = self._own(path)
        if not own & self._adding or own & self._held:
            return False
        for top, dirs, files in os.walk(path):
            if not dirs and not files:
                return False
            # git names a file by its real directory, and a link to a directory is a file
            # to it, which os.walk does not walk into
            real = Path(os.path.realpath(top))
            leaves = [*files, *(d for d in dirs if os.path.islink(os.path.join(top, d)))]
            if any(
                posix_path(os.path.relpath(real / leaf, self._root)) not in self._added
                for leaf in leaves
            ):
                return False
        return True

    def is_file(self, path: Path) -> bool:
        names = self._names(path)
        return bool(names & self._deleted) or (path.is_file() and not names & self._added)

    def is_dir(self, path: Path) -> bool:
        return bool(self._own(path) & self._held) or (path.is_dir() and not self._new(path))

    def entries(self, directory: Path) -> list[tuple[str, bool]]:
        found = {
            entry.name: self.is_file(entry)
            for entry in (directory.iterdir() if directory.is_dir() else ())
            if not self._new(entry)
        }
        for name in self._own(directory):
            prefix = "" if name == "." else f"{name}/"
            for path in self._deleted:
                if path.startswith(prefix):
                    first, below, _ = path[len(prefix) :].partition("/")
                    found[first] = not below
        return sorted(found.items())


def _nearest_above(path: str, project: str, manifests: frozenset[str]) -> bool:
    """Whether `path` is a `package.json` in a directory above `project`'s that is the
    nearest one to it at the base or at the head: none of `manifests`, those the head holds
    (`manifests_above`), lies between. TypeScript reads a file's `type`, `imports` and
    self-named `exports` from its nearest `package.json`. `path` counts where the head
    lacks it, as the one nearest at the base; one between that the base lacks is the
    window's too, and the nearest of those selects the member at the head."""
    path = posix_path(path)
    scope, directory = Path(project_scope(project)), Path(path).parent
    if Path(path).name != "package.json" or directory == Path("."):
        return False
    if directory not in scope.parents:
        return False
    nearer = [scope, *scope.parents[: scope.parents.index(directory)]]
    return not any(f"{d.as_posix()}/package.json" in manifests for d in nearer)


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    extended: ExtendedConfigs = _NOTHING_EXTENDED,
    hubs: frozenset[str] = frozenset(),
    missing: frozenset[str] = frozenset(),
    manifests: frozenset[str] = frozenset(),
) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes, changes to an
    umbrella config the member list is read from (`hubs`, `umbrella_configs`), and changes
    to a config a project reads besides its own, a tsconfig or a jsconfig: one a
    reference reads it through, or one any of them extends, or still names after it was
    deleted (`extended`, `extended_configs`), keep the full set, as does any change
    but a TypeScript source when the walk could not follow an entry. A TypeScript path
    that no named project owns keeps the full set when the window also selects a
    project or changes a manifest, a lockfile, a tsconfig or a jsconfig, and selects none
    when the window holds nothing else: the merge would drop it from every member's
    index.

    A member selected for its own config selects each member whose config shares its
    directory: a file there may be either's, and the merge reads a file's document only
    from the members that ran (`rebuilt_by`), so one the changed config dropped would
    keep its rows while a sibling that did not run still owns it.

    A changed `package.json` above a member's directory selects the member where it is
    the nearest one to that directory at either end of the window (`_nearest_above`,
    `manifests`), as its own does: it decides the `type` and `imports` of the files there.

    A selected member the tree does not hold (`missing`: its config deleted, or never
    there) owns nothing, as the harness assigns ownership, so its files fall to the most
    specific members in the tree whose directory holds its own (`_heirs`): those rebuild
    for it, as `app` does when the window deletes `app/worker/build.json`, though no
    tsconfig of `app` changed.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(
        is_shared_change(path) or posix_path(path) in hubs or extended.changes(path)
        for path in changed_paths
    ):
        return list(projects)
    selected = [
        project
        for project in projects
        if any(
            (project_owns(project, path) and is_index_trigger(path))
            # a member named by a config file: its own change is its own,
            # whatever the file is named — discovery made it a member
            or posix_path(path) == _member_stop_config(project)
            or _nearest_above(path, project, manifests)
            for path in changed_paths
        )
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path) and not any(project_owns(project, path) for project in projects)
    ]
    if unowned_ts and (selected or any(is_project_config_change(path) for path in changed_paths)):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest or config rebuilds every member, as before.
        return list(projects)
    scopes = {project_scope(project) for project in selected}
    present = [project for project in projects if project not in missing]
    for project in selected:
        if project in missing:
            scopes |= {project_scope(heir) for heir in _heirs(project, present)}
    return [project for project in projects if project_scope(project) in scopes]


def _heirs(project: str, present: list[str]) -> list[str]:
    """The members of `present` whose directory holds `project`'s, the most specific
    ones: those that own its files once it is gone, as the merge prefers an owner."""
    scope = project_scope(project)
    holders = [other for other in present if project_owns(other, scope)]
    best = max((scope_specificity(other) for other in holders), default=0)
    return [other for other in holders if scope_specificity(other) == best]


def _in_tree(checkout: Path, project: str) -> bool:
    """Whether the checkout holds `project`, a config file or a directory, as the
    harness tests a member before it indexes it."""
    path = checkout / project
    return path.is_file() or path.is_dir()


def _read_lines(path: Path | None) -> list[str]:
    """A `git_paths` list: NUL-separated names. A name may hold a newline, so the list is
    split on NUL only and nothing is stripped. A name that is not UTF-8 is dropped with a
    warning, as the converter drops it (`utf8_names`): no tier holds a row under one, so
    it selects no member."""
    if path is None or not path.is_file():
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in path.read_bytes().split(b"\0") if name))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--checkout", type=Path)
    filt.add_argument(
        "--umbrella",
        action="store_true",
        help="the projects are the checkout's umbrella members (`discover`): a change to "
        "an umbrella config they are read from keeps the full set",
    )
    filt.add_argument(
        "--base",
        help="the window's base commit: with --umbrella, a change to a config that was an "
        "umbrella config there keeps the full set too (`hubs_at`); with --workspace-paths, "
        "each changed manifest's name and export targets are compared with theirs there "
        "(`exports_moved`), and a changed path the diff from it lists as added is an "
        "added one, and one it lists as a link at either end a changed link "
        "(`sources_moved`)",
    )
    filt.add_argument(
        "--workspace-paths",
        action="store_true",
        help="the pass writes the workspace's `paths` aliases into the members' configs "
        "(scip_ts_paths.py): a window that moves one, by a manifest or by a file it adds or "
        "deletes or a link it changes, keeps the full set (`exports_moved`, `sources_moved`)",
    )
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument("projects", nargs="*")

    shared = sub.add_parser(
        "has-shared",
        help="exit 0 if the window contains a shared config or lockfile",
    )
    shared.add_argument("--changed-file-list", type=Path)
    shared.add_argument("--deleted-file-list", type=Path)

    same = sub.add_parser(
        "same-name",
        help="print the tracked files that share a directory and a name with an added or "
        "deleted TypeScript file (`same_name_files`), but those the window changed",
    )
    same.add_argument("--changed-file-list", type=Path)
    same.add_argument("--added-file-list", type=Path)
    same.add_argument("--deleted-file-list", type=Path)
    same.add_argument("--tracked-file-list", type=Path)

    plan = sub.add_parser(
        "plan",
        help="write the generated configs and print the indexer runs for member targets",
    )
    plan.add_argument("checkout", type=Path)
    plan.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full member set the merge assigns ownership over (default: the targets)",
    )
    plan.add_argument("targets", nargs="*")

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, tsconfig or "
        "jsconfig, a discovered member's own config, or a config one of them, or a "
        "project, extends or references, or, with --workspace-paths, adds or deletes a "
        "file or changes a link that moves an alias the paths rewrite writes",
    )
    config.add_argument("--checkout", type=Path)
    config.add_argument(
        "--base",
        help="the window's base commit: a changed path the diff from it lists as added is an "
        "added one, and one it lists as a link at either end a changed link",
    )
    config.add_argument(
        "--workspace-paths",
        action="store_true",
        help="the pass writes the workspace's `paths` aliases into the configs "
        "(scip_ts_paths.py): a window whose added or deleted files or changed links move "
        "one counts (`sources_moved`)",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)
    config.add_argument(
        "projects",
        nargs="*",
        help="the projects the pass indexes, so an explicit member config named something "
        "but tsconfig* or jsconfig* (build.json) counts as its member's change",
    )

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        try:
            projects = discover_umbrella_projects(args.checkout)
        except DiscoveryUnbounded as e:  # exit 0 with no member would read as no umbrella
            print(f"discover: {e}", file=sys.stderr)
            return 2
    elif args.cmd == "plan":
        # The plan's fields are NUL-terminated: see `write_plan`.
        for record in write_plan(args.checkout, list(args.targets), args.known_project or None):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "same-name":
        changed = set(_read_lines(args.changed_file_list))
        tracked = [path for path in _read_lines(args.tracked_file_list) if path not in changed]
        # NUL-terminated, as `git_paths` writes the window's lists the output joins
        added_or_deleted = _read_lines(args.added_file_list) + _read_lines(args.deleted_file_list)
        for path in same_name_files(added_or_deleted, tracked):
            sys.stdout.buffer.write(path.encode("utf-8") + b"\0")
        return 0
    elif args.cmd == "has-config":
        edited, deleted = _read_lines(args.changed_file_list), _read_lines(args.deleted_file_list)
        changed = edited + deleted
        projects = list(args.projects)
        try:
            extended = _NOTHING_EXTENDED
            if args.checkout:
                extended = extended_configs(args.checkout, args.projects)
                changed = _with_links(changed, manifest_links(args.checkout, args.projects))
            counted = any(
                is_member_config_change(p, projects) or extended.changes(p) for p in changed
            )
            if not counted and args.workspace_paths and args.checkout:
                counted = sources_moved(args.checkout, args.base, edited, deleted, projects)
        except Exception as e:  # noqa: BLE001 — exit 1 would read as "no config changed"
            print(
                f"has-config: cannot follow the tsconfig extends chains, the package.json"
                f" links or the files the workspace's exports resolve to: {e}",
                file=sys.stderr,
            )
            return 2
        return 0 if counted else 1
    else:
        edited, deleted = _read_lines(args.changed_file_list), _read_lines(args.deleted_file_list)
        changed = edited + deleted
        extended = (
            extended_configs(args.checkout, args.projects) if args.checkout else _NOTHING_EXTENDED
        )
        hubs: frozenset[str] = frozenset()
        moved = False
        try:
            if args.umbrella and args.checkout:
                hubs = umbrella_configs(args.checkout)
                if args.base:
                    hubs |= hubs_at(args.checkout, args.base, changed, args.projects)
            if args.checkout:
                changed = _with_links(changed, manifest_links(args.checkout, args.projects))
                if args.workspace_paths:
                    moved = exports_moved(args.checkout, args.base, changed) or sources_moved(
                        args.checkout, args.base, edited, deleted, args.projects
                    )
        except DiscoveryUnbounded as e:
            print(f"filter: {e}", file=sys.stderr)
            return 2
        except subprocess.CalledProcessError as e:  # the base, which git cannot read
            print(f"filter: {e}: {e.stderr.decode(errors='replace').strip()}", file=sys.stderr)
            return 2
        missing = frozenset(
            project
            for project in args.projects
            if args.checkout and not _in_tree(args.checkout, project)
        )
        manifests = manifests_above(args.checkout, args.projects) if args.checkout else frozenset()
        projects = (
            list(args.projects)
            if moved
            else select_projects_for_delta(
                list(args.projects), changed, extended, hubs, missing, manifests
            )
        )
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
