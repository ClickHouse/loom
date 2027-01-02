#!/usr/bin/env python3
"""Give scip-typescript a way to follow workspace imports without a build.

In a pnpm / yarn monorepo a package's `exports` table points at its BUILD
output (`@langfuse/shared` → `./dist/src/index.js`). On a checkout that was
only `install`ed, TypeScript resolves `import { f } from "@langfuse/shared"`
to nothing, scip-typescript records the reference as an untyped external,
and every cross-package call edge is lost (langfuse: 0 compiler edges into
`packages/shared` from `web/` and `worker/` on the first index).

This script derives `compilerOptions.paths` entries from every workspace
package's `exports` (and `main` / `types`), mapping each specifier to the
SOURCE file the build target came from (`dist/` → `src/`, `.js` → `.ts` /
`.tsx`, an existing file wins), and writes them into the consumer packages'
`tsconfig.json`, or into the files `--config` names, which are the configs
the indexer is given — a backup `<name>.scip-bak` sits beside each, and
`--restore` with the same arguments puts the originals back, those of an
earlier run that was killed among them. A rewritten config records its
backup's name and what it holds, so a restore replaces no other config and
removes no other file, and a digest of itself: one edited since is the
project's own, which a restore leaves as it is, its backup beside it, and a
later run backs up before it writes over it. Where anything lies at that name already, the backup
takes one of its own; the backup of a run killed before it rewrote the config,
or whose rewritten config a checkout replaced, is recorded nowhere and stays.
Each config is computed from the configs as the project wrote them,
so one that extends a config rewritten in the same pass gets the same entries
in either order, and never the entries added for that parent. A `paths`
written into a tsconfig replaces the one its `extends` chain set, so the
aliases in effect are carried over, and the added entries are written against
the `baseUrl` in effect, which is left as it is. An entry is left out when an
alias in effect already matches its specifier. Run it before
`scip-typescript index` on a checkout that has no build output; skip it on a
built checkout.

    python scip_ts_paths.py <checkout> [--config <tsconfig>]... [--restore] [--dry-run]
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Container, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple, NoReturn, Protocol

_BUILD_DIRS = ("dist", "build", "lib", "out", "esm", "cjs")
_SRC_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_CONDITIONS = ("types", "import", "module", "default", "require", "node")
_CONFIG_DIR = "${configdir}"


def _pick(target):
    if isinstance(target, str):
        return target
    if isinstance(target, dict):
        for cond in _CONDITIONS:
            if cond in target:
                picked = _pick(target[cond])
                if picked:
                    return picked
        for value in target.values():
            picked = _pick(value)
            if picked:
                return picked
    return ""


class Files(Protocol):
    """The files a package's sources are read from (`package_sources`): the checkout as it
    is (`_Disk`), or another tree of the same packages, such as a delta window's base
    (`scip_ts_projects.sources_moved`)."""

    def is_file(self, path: Path) -> bool: ...

    def is_dir(self, path: Path) -> bool: ...

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> Iterable[tuple[str, bool]]:
        """(name, whether it is a file) of each entry of `directory` whose name `keep`
        takes, by name. The names are listed first, and each entry is then read as it is
        asked for: a read that stops early reads no more entries. `keep` spares the tree
        the read of an entry; a reader still checks each name it gets (`_stars`)."""
        ...


class _Disk:
    """The checkout as it is."""

    def is_file(self, path: Path) -> bool:
        return path.is_file()

    def is_dir(self, path: Path) -> bool:
        return path.is_dir()

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> Iterator[tuple[str, bool]]:
        names = sorted(filter(keep, os.listdir(directory)))
        # a link that loops, or that passes a file, is no file, as `Path.is_file` reads it
        return ((name, os.path.isfile(directory / name)) for name in names)


_ON_DISK: Files = _Disk()


def _in_package(target: str) -> str:
    """`target`, or the part of one before its `*`, relative to its package: without a
    leading `./`, and without a leading `/` after it. The compiler reads `.//dist/a.js` as
    `dist/a.js`; a `typesVersions` path that starts with `/` it reads on the host, and this
    reads inside the package, so a window rebuilds more, never less."""
    return target.removeprefix("./").lstrip("/")


def _source_for(pkg_dir: Path, target: str, files: Files = _ON_DISK) -> Path | None:
    """The source file a build target was emitted from, if it exists."""
    rel = _in_package(target)
    stem = re.sub(r"\.d\.ts$|\.(js|mjs|cjs|jsx|ts|tsx)$", "", rel)
    forms = [stem]
    segs = stem.split("/")
    if segs and segs[0] in _BUILD_DIRS:
        forms.append("/".join(["src", *segs[1:]]))
        forms.append("/".join(segs[1:]))
    for form in forms:
        for ext in _SRC_EXTS:
            p = pkg_dir / (form + ext)
            if files.is_file(p):
                return p
        for ext in _SRC_EXTS:
            p = pkg_dir / form / ("index" + ext)
            if files.is_file(p):
                return p
    return None


def decoded(data: bytes) -> str:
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


def manifest(data: bytes) -> Any:
    """A `package.json`'s bytes as the rewrite reads them: decoded as the compiler decodes
    the file (`decoded`), and read as it reads a config, past comments and trailing commas
    (`jsonc`); None where they hold no JSON."""
    return jsonc(decoded(data))


def indexed_manifest(data: bytes) -> Any:
    """A `package.json`'s bytes as scip-typescript reads them to name the package of the
    files below it (`Packages.symbol`): their text as UTF-8, a byte that is none read as
    U+FFFD and a byte order mark kept, parsed as strict JSON (`JSON.parse`), which a byte
    order mark, a comment, a trailing comma or `NaN` fails; None where it fails, where
    scip-typescript gives those files the anonymous package."""
    try:
        return json.loads(data.decode("utf-8", "replace"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None


def _no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is no JSON")


def workspace_packages(
    root: Path, read: Callable[[bytes], Any] = manifest, *, linked: bool = True
) -> list[tuple[str, Path, dict]]:
    """(name, directory, package.json) for every named package.json under
    `root` outside node_modules and dot-directories, sorted by path so every
    run sees the packages in the same order (`package_scopes`, each read by `read`, one
    that is a link only where `linked`). The converter maps symbols to directories
    through the same list, each manifest read as scip-typescript reads it
    (`indexed_manifest`), which passes over one that is a link."""
    return [package for package in package_scopes(root, read, linked=linked) if package[0]]


def package_scopes(
    root: Path, read: Callable[[bytes], Any] = manifest, *, linked: bool = True
) -> list[tuple[str, Path, dict]]:
    """The package scopes under `root` (`package_tree`), each `package.json` read by `read`,
    by default as the compiler reads it (`manifest`), one that is a link only where
    `linked`."""
    return package_tree(root, read, linked=linked).scopes


class PackageTree(NamedTuple):
    """What a walk of a checkout finds (`package_tree`): its package scopes, each
    directory that holds a `node_modules`, each dot-directory it passes over, and each
    link to a directory it passes over."""

    scopes: list[tuple[str, Path, dict]]
    linking: list[Path]
    hidden: list[Path]
    directory_links: list[Path]


def package_tree(
    root: Path, read: Callable[[bytes], Any] = manifest, *, linked: bool = True
) -> PackageTree:
    """(name, directory, package.json) for every package.json under `root` outside
    node_modules and dot-directories, its name "" where it names none, sorted by path:
    the package scopes the compiler finds a file's nearest `package.json` in, whose
    `imports` a `#` import resolves by, named or not. Each is read by `read`, by default
    as the compiler reads it (`manifest`), past a byte order mark; one that holds no JSON
    object reads as `{}`, as the compiler reads one it cannot parse (`readJson`), a scope
    that names nothing. A `package.json` that is a link counts only where `linked`: the
    compiler follows it, while scip-typescript passes over it (`Packages.symbol`:
    `fs.lstatSync(p).isFile()`). Also each directory the walk passes that holds a
    `node_modules`, from which a file below it can resolve a package's name, a link of
    that name among them whether it leads anywhere or not, as one that leads nowhere at
    the head led to a copy the window deleted, each dot-directory it passes over, and
    each link to a directory it passes over outside those, which the compiler reads a
    file below as one below its directory, each list sorted. The walk tests each
    directory it keeps for a link once, as `os.walk` does where it follows none."""
    found = []
    linking = []
    hidden = []
    directory_links = []
    for top, dirs, files in os.walk(root, followlinks=True):
        # the walk lists a link that leads nowhere among the files
        if "node_modules" in dirs or (
            "node_modules" in files and os.path.islink(os.path.join(top, "node_modules"))
        ):
            linking.append(Path(top))
        hidden += [Path(top, d) for d in dirs if d.startswith(".")]
        # the walk does not go into what the list leaves out, nor into a link
        kept = [d for d in dirs if d != "node_modules" and not d.startswith(".")]
        links = {d for d in kept if os.path.islink(os.path.join(top, d))}
        directory_links += [Path(top, d) for d in links]
        dirs[:] = [d for d in kept if d not in links]
        if "package.json" in files and (linked or not os.path.islink(Path(top, "package.json"))):
            found.append(Path(top) / "package.json")
    out = []
    for pj in sorted(found):
        try:
            data = read(pj.read_bytes())
        except OSError:
            continue
        data = data if isinstance(data, dict) else {}
        name = data.get("name")
        out.append((name if isinstance(name, str) else "", pj.parent, data))
    return PackageTree(out, sorted(linking), sorted(hidden), sorted(directory_links))


def _pattern_dirs(pkg_dir: Path, rel: str, files: Files) -> Iterator[tuple[Path, Iterator[str]]]:
    """The directory of each form of a pattern target whose part before its `*` is `rel`,
    relative to the package in `pkg_dir` (`_in_package`), in order, with what the `*`
    takes for each entry of it, listed as it is asked for (`_stars`), nothing where
    `files` holds no directory there: the target's directory, and for one directly below
    a build directory its source form, then the form without the build directory
    (`dist/*` → `dist/`, `src/`, then the package's own directory;
    `dist/src/features/*/index.js` → `dist/src/features/`, `src/src/features/`, then
    `src/features/`). The rewrite expands the pattern in the first that lists an entry
    the `*` takes (`_expand_pattern`): an empty `dist/`, or one that holds only a
    dot-file, lists none."""
    segs = rel.rstrip("/").split("/") if rel.strip("/") else []
    roots = [rel]
    if segs and segs[0] in _BUILD_DIRS:
        slash = "/" if rel.endswith("/") else ""
        roots.append("/".join(["src", *segs[1:]]) + slash)
        # the package itself, as "", where no directory is left after the build one
        roots.append("/".join(segs[1:]) + slash if segs[1:] else "")
    for root in roots:
        base = pkg_dir / root if root else pkg_dir
        parent = base if root.endswith("/") or not root else base.parent
        prefix = "" if root.endswith("/") or not root else base.name
        yield parent, _stars(files, parent, prefix) if files.is_dir(parent) else iter(())


def _takes(prefix: str, name: str) -> bool:
    """Whether a pattern's `*` after `prefix` takes an entry named `name`: it starts with
    `prefix`, and the rest is neither empty nor starts with a dot."""
    return name.startswith(prefix) and name[len(prefix) : len(prefix) + 1] not in ("", ".")


def _stars(files: Files, directory: Path, prefix: str) -> Iterator[str]:
    """What a pattern's `*` after `prefix` takes for each entry of `directory` it takes
    (`_takes`), listed in `files` once the first is asked for: the rest of the name, a
    file's without its extension. The tree's own filter spares it the read of the
    others."""
    takes = functools.partial(_takes, prefix)
    for name, is_file in files.entries(directory, takes):
        if takes(name):
            star = name[len(prefix) :]
            yield re.sub(r"\.(d\.ts|tsx?|jsx?|mjs|cjs)$", "", star) if is_file else star


def _pattern_roots(pkg_dir: Path, rel: str, files: Files) -> list[Path]:
    """The directories of a pattern target's forms (`_pattern_dirs`) up to the one the
    rewrite expands it in, that one included, whether `files` holds them or not, each
    read up to its first entry the `*` takes; every one where none lists one. An earlier
    one the window changes, such as a link it retargets or deletes, moves the pattern as
    much (`_reads_through`), though no tree may show it: a window's base reads a link the
    window deletes as the file git records, with no directory behind it."""
    out = []
    for parent, stars in _pattern_dirs(pkg_dir, rel, files):
        out.append(parent)
        if next(stars, None) is not None:
            break
    return out


def _expand_pattern(
    pkg_dir: Path, key: str, target: str, files: Files = _ON_DISK
) -> list[tuple[str, str]]:
    """Every concrete (subpath, target) a `*` export names, a star for each entry of the
    directory the rewrite expands it in (`_pattern_dirs`)."""
    head = target.partition("*")[0]
    for _parent, stars in _pattern_dirs(pkg_dir, _in_package(head), files):
        if found := list(stars):
            return [(key.replace("*", star), target.replace("*", star)) for star in found]
    return []


def _relative(path: Path, base: Path, dotted: bool) -> str:
    """`path` relative to `base`; `dotted` writes the leading `./` that a
    `paths` entry needs when no `baseUrl` is in effect."""
    rel = os.path.relpath(path, base).replace(os.sep, "/")
    return "./" + rel if dotted and not rel.startswith("../") and rel != ".." else rel


def package_sources(
    name: str, pkg_dir: Path, data: dict[str, Any], files: Files = _ON_DISK
) -> dict[str, Path]:
    """{specifier: source file} for every exported subpath of the package `name` whose
    `package.json`, in `pkg_dir`, holds `data`: the source each target of its `exports`,
    or else its `types`, `module` or `main`, was emitted from (`_source_for`), the first
    file `files` holds of the forms the target can have, `src/index.ts` before
    `src/index/index.ts` for `./dist/index.js`. A target with no such file maps nothing,
    and a pattern export maps a specifier for each entry `files` lists under its target's
    source root (`_expand_pattern`)."""
    exports = data.get("exports")
    entries: list[tuple[str, str]] = []
    if isinstance(exports, dict) and any(k.startswith(".") for k in exports):
        for key, target in exports.items():
            picked = _pick(target)
            if not picked:
                continue
            if "*" in key:
                # A pattern export (`./features/*` →
                # `./dist/src/features/*/index.js`) is expanded over the
                # directories that exist under the target's source root
                entries.extend(_expand_pattern(pkg_dir, key, picked, files))
                continue
            entries.append((key, picked))
    else:
        picked = _pick(exports) if exports else ""
        fallback = data.get("types") or data.get("module") or data.get("main") or ""
        picked = picked or str(fallback)
        if picked:
            entries.append((".", picked))
    sources: dict[str, Path] = {}
    for key, target in entries:
        src = _source_for(pkg_dir, target, files)
        if src is not None:
            sources[name if key == "." else name + key[1:]] = src
    return sources


# the extensions the compiler tries for a module, declarations among them
RESOLVED_EXTS = (
    *(".ts", ".tsx", ".d.ts", ".mts", ".d.mts", ".cts", ".d.cts"),
    *(".js", ".jsx", ".mjs", ".cjs", ".json"),
)
_MODULE_EXT = re.compile(r"\.d\.[mc]?ts$|\.[mc]?[jt]s$|\.[jt]sx$")


def leaves(target: Any) -> Iterator[str]:
    """Each target an `exports` value names, under any condition or in a fallback list."""
    if isinstance(target, str):
        yield target
    elif isinstance(target, (dict, list)):
        for value in target.values() if isinstance(target, dict) else target:
            yield from leaves(value)


def _star_of(pattern: str, rel: str) -> str | None:
    """What the `*` of `pattern` matches in `rel`, '' where `pattern` holds none and is
    `rel`; None where it does not match."""
    head, star, tail = pattern.partition("*")
    if not star:
        return "" if rel == pattern else None
    if len(rel) < len(head) + len(tail) or not (rel.startswith(head) and rel.endswith(tail)):
        return None
    return rel[len(head) : len(rel) - len(tail)]


def _redirected(target: str, data: dict[str, Any]) -> list[str]:
    """`target`, relative to its package, and each path a `typesVersions` mapping of the
    package's `package.json` (`data`) sends it to, under any version range."""
    rel = _in_package(target)
    out = [rel]
    versions = data.get("typesVersions")
    for mapping in versions.values() if isinstance(versions, dict) else ():
        for pattern, sent in mapping.items() if isinstance(mapping, dict) else ():
            if (part := _star_of(pattern, rel)) is None:
                continue
            for to in sent if isinstance(sent, list) else [sent]:
                if isinstance(to, str):
                    out.append(_in_package(to.replace("*", part)))
    return out


def export_entries(data: dict[str, Any]) -> list[tuple[str, Any]]:
    """(key, target) of each entry of the `exports` of a package whose `package.json` holds
    `data`, `./feature` and `./*` among them, or `.` alone, for all of them, where they
    name no subpath or it has none."""
    exports = data.get("exports")
    if isinstance(exports, dict) and any(k.startswith(".") for k in exports):
        return [(k, v) for k, v in exports.items() if k.startswith(".")]
    return [(".", exports)]


def _own_paths(
    pkg_dir: Path,
    data: dict[str, Any],
    keys: Container[str] | None,
    reached_at: Iterable[Path] = (),
) -> list[Path]:
    """The package's own path as a file (`as_file`), for `.`, at each path in node_modules
    of `reached_at`: `node_modules/@x/lib.ts` for `node_modules/@x/lib`, which through a
    scope directory linked to `packages/` is `packages/lib.ts`. For each other entry of
    `keys` (`export_entries`, each without), a pattern's aside, the package's path joined
    with its subpath, as a file and then as a directory, `feature.ts`, then
    `feature/index.ts`, for `./feature`, and for a subpath of another extension the file
    itself, `data.json` for `./data.json`, or the same forms of the path a `typesVersions`
    pattern that matches the subpath sends it to, which it reads instead; both count.
    Through a link in node_modules the compiler tries them before the package's fields, a
    module suffix after the name, where it reads no `exports` (tsc 5.9.3): for `.` under
    Node10 and `bundler` with `resolvePackageJsonExports: false`, and under `bundler`, and
    `node16` and `nodenext` from a file of CommonJS format, where the entry at that
    `node_modules` has no `exports`, or no directory of the name is there, as for a
    nearer `src/node_modules/@x/lib.ts`; and for a subpath, which only an entry of
    `exports` names, under Node10 and `bundler` with `resolvePackageJsonExports: false`,
    which read none."""
    files: list[Path] = []
    if keys is None or "." in keys:
        for at in reached_at:
            files += as_file(at.parent, at.name)
    for key, _target in export_entries(data):
        if key == "." or "*" in key or (keys is not None and key not in keys):
            continue
        for rel in _redirected(key, data):
            files += as_file(pkg_dir, rel)
            files += [pkg_dir / rel / f"index{ext}" for ext in RESOLVED_EXTS]
            if _declaration(rel):
                files.append(pkg_dir / rel)
    return files


def as_file(parent: Path, rel: str) -> list[Path]:
    """The files the compiler tries for the path `rel` in `parent` as a file: less a known
    extension, then whole, with each extension it adds, and for a path of an extension
    neither TypeScript's nor JavaScript's its declaration (`_declaration`): `chart.ts`,
    then `chart.js.ts`, for `chart.js`, and `lib.d.v2.ts` for `lib.v2`, as it reads the
    text after the last dot as an extension (tsc 5.9.3)."""
    names = dict.fromkeys((_MODULE_EXT.sub("", rel), rel))
    files = [parent / f"{name}{ext}" for name in names for ext in RESOLVED_EXTS]
    if declaration := _declaration(rel):
        files.append(parent / declaration)
    return files


def _declaration(rel: str) -> str | None:
    """The declaration the compiler tries for the path `rel` of an extension `_MODULE_EXT`
    leaves, such as `.css` or `.json`, whether `allowArbitraryExtensions` is set or not:
    `src/index.d.css.ts` for `src/index.css`. None for a path of another extension or of
    none."""
    if _MODULE_EXT.search(rel) or (dot := rel.rfind(".")) <= rel.rfind("/"):
        return None
    return f"{rel[:dot]}.d{rel[dot:]}.ts"


def resolution_candidates(
    pkg_dir: Path,
    data: dict[str, Any],
    base: Files,
    keys: Container[str] | None = None,
    *,
    roots: bool = True,
    own_path: bool = True,
    reached_at: Iterable[Path] = (),
) -> tuple[list[Path], list[Path]]:
    """The files the compiler can resolve an import of an entry of the package whose
    `package.json`, in `pkg_dir`, holds `data`, to with no `paths` alias, whatever the
    importing file's conditions: for each target of its `exports`, under every condition,
    and its `types`, `typings`, `module` and `main`, and the `index` an import of none
    takes, each where `typesVersions` sends it too, the forms it can be emitted from
    (`_source_for`) with each extension the compiler tries, declarations among them, and
    an `index` below each form; for a target of an extension neither TypeScript's nor
    JavaScript's, such as `.css` or `.json`, the declaration the compiler tries for it,
    `src/index.d.css.ts` for `src/index.css`, whether `allowArbitraryExtensions` is set or
    not, as without it the compiler resolves the import to that file all the same and
    reports it. Also, where `roots`, the directories a pattern target's entries lie
    in, whether the checkout or another tree of it (`base`, such as a window's base)
    holds them or not, as neither shows the directory a link the window deletes led to:
    where `keys` is given, the target's own, below which the compiler can take any entry;
    without, in each tree, every directory of the target's forms up to the one the
    rewrite expands the pattern in, that one included (`_pattern_roots`), `src/` after an
    empty `dist/`. A subpath import no entry names, which the compiler resolves by path,
    of a package with no `exports` or, under Node10 or `bundler` with
    `resolvePackageJsonExports: false`, one its `exports` leaves out, is not read. Where
    `keys` is given, only the entries of those keys (`export_entries`), `.` with the
    fields and the `index`, and each by the target's own form alone, as the compiler reads
    it through a link in node_modules; for a config the rewrite patches, a source of
    another form moves the alias it writes instead (`_source_for`). Without `keys`, the
    forms the rewrite maps a target to count as well: more than the compiler takes through
    a link, so a window rebuilds more, never less. Where `own_path`, the package's own
    path counts too, alone, at each path in node_modules of `reached_at`, and joined with
    each entry's subpath (`_own_paths`), which the compiler tries through a link where it
    reads no `exports`, the configs' resolution unknown here, so under each, `exports` or
    not."""
    named = [
        leaf
        for key, target in export_entries(data)
        if keys is None or key in keys
        for leaf in leaves(target)
    ]
    if keys is None or "." in keys:
        named += ["index"]
        named += [
            v for k in ("types", "typings", "module", "main") if isinstance(v := data.get(k), str)
        ]
    files = _own_paths(pkg_dir, data, keys, reached_at) if own_path else []
    heads: dict[str, None] = {}  # a pattern target's part before its `*`, once each
    for rel in (r for target in named for r in _redirected(target, data)):
        head, star, _ = rel.partition("*")
        if star:
            heads[head] = None
            continue
        stem = _MODULE_EXT.sub("", rel)
        segs = stem.split("/") if stem else []
        forms = [stem]
        if keys is None and segs and segs[0] in _BUILD_DIRS:
            forms += ["/".join(["src", *segs[1:]]), "/".join(segs[1:])]
        files.append(pkg_dir / rel)
        if declaration := _declaration(rel):
            files.append(pkg_dir / declaration)
        for form in forms:
            files += [pkg_dir / f"{form}{ext}" for ext in RESOLVED_EXTS]
            files += [pkg_dir / form / f"index{ext}" for ext in RESOLVED_EXTS]
    trees = (_ON_DISK, base)
    below: list[Path] = []
    for head in heads if roots else ():
        if keys is None:
            below += [found for t in trees for found in _pattern_roots(pkg_dir, head, t)]
        else:
            below.append(pkg_dir / head.rpartition("/")[0])
    return list(dict.fromkeys(files)), list(dict.fromkeys(below))


def paths_for(
    consumer_dir: Path, packages: list[tuple[str, Path, dict]], base_url: Path | None = None
) -> dict[str, list[str]]:
    """{specifier: [relative source path]} for every exported subpath of
    every OTHER workspace package (`package_sources`), relative to the `baseUrl`
    in effect, or to the consumer's tsconfig when there is none."""
    paths: dict[str, list[str]] = {}
    for name, pkg_dir, data in packages:
        if pkg_dir == consumer_dir:
            continue
        for spec, src in package_sources(name, pkg_dir, data).items():
            paths[spec] = [_relative(src, base_url or consumer_dir, base_url is None)]
    return paths


def _config_text(path: Path) -> str:
    """A tsconfig as the project wrote it: the backup of one this script has
    patched (`_original`), else the file itself, followed link by link, as the
    file a link or a backed-up link leads to can be patched too."""
    for _ in range(_LINKS_FOLLOWED):
        path = _original(path) or path
        if not path.is_symlink():
            break
        path = Path(os.path.realpath(path.parent), os.readlink(path))
    return path.read_text(encoding="utf-8")


# links in a row a path resolves through at most, as on Linux; a loop reads as an error
_LINKS_FOLLOWED = 40


# the key a patched config records its backup under, by name and by what it holds
# (`_digest`), and what it held itself as the pass wrote it, the digest of it there left
# out (`_as_patched`); the compiler reads past it, as it does any key it does not know
_BACKED_UP = "scipBackup"


def _digest(path: Path, without: str = "") -> str:
    """A digest of what `path` holds as git records it: a link by its target, a file by its
    bytes, those of `without` left out, and whether it is executable. Raises `OSError`
    where neither lies there."""
    if path.is_symlink():
        held = b"120000 " + os.fsencode(os.readlink(path))
    else:
        mode = b"100755 " if path.stat().st_mode & 0o100 else b"100644 "
        held = mode + path.read_bytes().replace(without.encode(), b"")
    return hashlib.sha256(held).hexdigest()


def _holds(path: Path, digest: object, without: str = "") -> bool:
    """Whether a file or a link that holds `digest` (`_digest`) lies at `path`."""
    try:
        return _digest(path, without) == digest
    except OSError:
        return False


def _record(tsconfig: Path) -> dict[str, Any] | None:
    """What a pass recorded in the config at `tsconfig` (`_BACKED_UP`), edited since or not;
    None for a link, and for a config that holds no record."""
    if tsconfig.is_symlink():
        return None
    try:
        cfg = _parse_tsconfig(tsconfig.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    record = (cfg or {}).get(_BACKED_UP)
    return record if isinstance(record, dict) else None


def _as_patched(tsconfig: Path, record: dict[str, Any]) -> bool:
    """Whether the config at `tsconfig` is as the pass that left `record` in it wrote it."""
    written = record.get("written")
    return isinstance(written, str) and _holds(tsconfig, written, without=written)


def _reserved(tsconfig: Path) -> Path:
    """A new, empty file for the backup of `tsconfig` to take the place of: at
    `<name>.scip-bak`, or, where anything lies there, at a name with a part no other has.
    Each is made only where nothing lies, so it is no file of the project's."""
    backup = tsconfig.with_name(f"{tsconfig.name}.scip-bak")
    try:
        backup.touch(exist_ok=False)
    except FileExistsError:
        fd, name = tempfile.mkstemp(".scip-bak", f"{tsconfig.name}.", tsconfig.parent)
        os.close(fd)
        backup = Path(name)
    return backup


def _original(tsconfig: Path) -> Path | None:
    """The backup of the config `_patch` wrote the one at `tsconfig` over, whichever pass
    did: the one the patched config names, where it holds what that config records
    (`_BACKED_UP`). None where the config at `tsconfig` is no patched one, such as a link,
    or was edited since, which makes it the project's own, or its backup is gone."""
    record = _record(tsconfig)
    if record is None or not _as_patched(tsconfig, record):
        return None
    if not isinstance(name := record.get("name"), str):
        return None
    if not re.fullmatch(rf"{re.escape(tsconfig.name)}\.(\w+\.)?scip-bak", name):  # `_reserved`
        return None
    backup = tsconfig.with_name(name)
    return backup if _holds(backup, record.get("digest")) else None


def _parse_tsconfig(text: str) -> dict[str, Any] | None:
    cfg = jsonc(text)
    return cfg if isinstance(cfg, dict) else None


def jsonc(text: str) -> Any:
    """The JSON value of `text` as the compiler reads a config or a `package.json`, past a
    byte order mark, and, outside strings, comments, trailing commas and the whitespace
    its scanner reads that JSON does not (`_JSONC_SKIPPED`), each line comment ended by
    any line terminator it reads; None where it holds no JSON, `NaN` and `Infinity` being
    none, as the compiler reads such text (`readJson`: `{}`). Text that is JSON as it
    stands is read as it is."""
    # TypeScript reads a file without its byte order mark, which json rejects
    text = text.removeprefix("\ufeff")
    try:
        return json.loads(text, parse_constant=_no_constant)
    except ValueError:
        pass
    except RecursionError:
        return None
    # each skipped stretch a space, a string as written: `"@/*"` is a path pattern, not a
    # comment, and `",}"` is no trailing comma
    stripped = _JSONC_SKIPPED.sub(lambda m: m.group(1) or " ", text)
    stripped = _TRAILING_COMMA.sub(lambda m: m.group(1) or "", stripped)
    try:
        return json.loads(stripped, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None


# a string, or what JSON does not take outside one that the compiler's scanner skips: a
# line comment, which ends at a line feed, a carriage return or a line or paragraph
# separator, a block comment, and whitespace besides JSON's (`isWhiteSpaceLike`)
_JSONC_SKIPPED = re.compile(
    r'("(?:\\.|[^"\\])*")|//[^\n\r\u2028\u2029]*|/\*.*?\*/'
    r"|[\v\f\u00a0\u0085\u1680\u2000-\u200b\u2028\u2029\u202f\u205f\u3000\ufeff]",
    re.S,
)
# a string, or a comma before the `}` or `]` that closes its object or list
_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=[ \t\n\r]*[}\]])')


def _extends_target(spec: str, from_dir: Path) -> Path | None:
    """The file an `extends` entry names: a path from the extending config,
    or a config under `node_modules` found by its path. A package that names
    its config through `exports` or a `tsconfig` field is not resolved."""
    if spec.startswith((".", "/")):
        bases = [from_dir / spec]
    else:
        bases = [d / "node_modules" / spec for d in (from_dir, *from_dir.parents)]
    for base in bases:
        for cand in (base, base.with_name(base.name + ".json"), base / "tsconfig.json"):
            if os.path.isfile(cand):  # a stat error is no file, as TypeScript reads one
                return cand
    return None


def _has_config_dir(value: str) -> bool:
    """TypeScript matches the `${configDir}` template in any case."""
    return value[: len(_CONFIG_DIR)].lower() == _CONFIG_DIR


def _from_config(value: str, cfg_dir: Path, leaf_dir: Path) -> Path:
    """A relative option value as a directory: from the config that wrote
    it, or from the extending config for `${configDir}`."""
    if _has_config_dir(value):
        return Path(os.path.normpath(leaf_dir / value[len(_CONFIG_DIR) :].lstrip("/")))
    return Path(os.path.normpath(cfg_dir / value))


class ExtendsNotFollowed(Exception):
    """An `extends` entry that cannot be resolved or parsed: the options it
    would give are unknown, so a `paths` written over them could replace
    aliases this script cannot see."""


class InEffect(NamedTuple):
    """The options the rewrite reads in effect for a tsconfig (`effective_options`)."""

    paths: dict[str, Any] | None
    # the directory the `paths` entries resolve from without a `baseUrl`
    paths_dir: Path
    base_url: Path | None
    # `compilerOptions.moduleSuffixes`, None where no config of the chain sets them
    suffixes: list[str] | None
    # `compilerOptions.moduleResolution` and `module`, lower case, None where unset
    resolution: str | None
    module: str | None
    # whether `compilerOptions.outDir` or `declarationDir` is set, where the compiler reads
    # a package's own export of an output path as the source it is emitted from
    emits: bool

    @property
    def package_scoped(self) -> bool:
        """Whether the compiler resolves a package's own name by its `exports`, and a `#`
        import by its `imports`, from a file of the package: under `node16`, `nodenext`
        and `bundler`, which `moduleResolution` names or `module` implies (`node16`,
        `node18`, `node20` and `nodenext`, and `preserve` for `bundler`). A resolution it
        does not know counts as one that does."""
        if self.resolution is not None:
            return self.resolution not in ("node", "node10", "classic")
        return self.module in ("node16", "node18", "node20", "nodenext", "preserve")

    @property
    def tried(self) -> tuple[str, ...]:
        """The module suffixes the compiler tries each name under: `("",)` where none are
        set or they are empty, as it then tries each name as it is."""
        return tuple(self.suffixes) if self.suffixes else ("",)

    def takes(self, spec: str) -> bool:
        """Whether an alias in effect takes the specifier `spec` (`_matched`), which
        `_patch` then leaves to it."""
        return _matched(spec, self.paths or {})


def effective_options(
    cfg: dict[str, Any],
    cfg_dir: Path,
    leaf_dir: Path,
    seen: frozenset[Path] = frozenset(),
    extended: Callable[[str, Path], Path | None] = _extends_target,
) -> InEffect:
    """The options in effect for a tsconfig (`InEffect`). Each option comes from
    the last config in the `extends` chain that sets it, whole. `extended` finds the
    config an `extends` entry of a config in a directory names, None where it finds
    none: the rewrite's own lookup by the entry's path (`_extends_target`) unless given.
    `seen` holds the configs being walked: one met again is skipped, as TypeScript's
    resolution stack does (TS18000). Raises `ExtendsNotFollowed`."""
    paths: dict[str, Any] | None = None
    paths_dir, base_url, suffixes = cfg_dir, None, None
    resolution: str | None = None
    module: str | None = None
    emits = False
    ext = cfg.get("extends")
    specs = [ext] if isinstance(ext, str) else ext if isinstance(ext, list) else []
    for spec in specs:
        target = extended(spec, cfg_dir) if isinstance(spec, str) else None
        if target is not None and target.resolve() in seen:
            continue
        try:
            parent = _parse_tsconfig(_config_text(target)) if target else None
        except OSError:
            parent = None
        if target is None or parent is None:
            raise ExtendsNotFollowed(str(spec))
        within = seen | {target.resolve()}
        inherited = effective_options(parent, target.parent, leaf_dir, within, extended)
        if inherited.paths is not None:
            paths, paths_dir = inherited.paths, inherited.paths_dir
        base_url = inherited.base_url or base_url
        suffixes = inherited.suffixes if inherited.suffixes is not None else suffixes
        resolution = inherited.resolution or resolution
        module = inherited.module or module
        emits = inherited.emits or emits
    co = cfg.get("compilerOptions")
    if isinstance(co, dict):
        if isinstance(co.get("paths"), dict):
            paths, paths_dir = co["paths"], cfg_dir
        if isinstance(co.get("baseUrl"), str):
            base_url = _from_config(co["baseUrl"], cfg_dir, leaf_dir)
        if isinstance(co.get("moduleSuffixes"), list):
            suffixes = [s for s in co["moduleSuffixes"] if isinstance(s, str)]
        if isinstance(co.get("moduleResolution"), str):
            resolution = co["moduleResolution"].lower()
        if isinstance(co.get("module"), str):
            module = co["module"].lower()
        emits = emits or any(isinstance(co.get(k), str) for k in ("outDir", "declarationDir"))
    return InEffect(paths, paths_dir, base_url, suffixes, resolution, module, emits)


def _read(
    tsconfig: Path, extended: Callable[[str, Path], Path | None] = _extends_target
) -> tuple[dict[str, Any], InEffect]:
    """A tsconfig as the project wrote it (`_config_text`), and its options in effect
    (`effective_options`, each `extends` entry found by `extended`). Raises
    `ExtendsNotFollowed`, and `ValueError` where it does not parse."""
    if (cfg := _parse_tsconfig(_config_text(tsconfig))) is None:
        raise ValueError("not parseable")
    return cfg, effective_options(
        cfg, tsconfig.parent, tsconfig.parent, frozenset({tsconfig.resolve()}), extended
    )


def in_effect(
    config: Path, extended: Callable[[str, Path], Path | None] = _extends_target
) -> InEffect | None:
    """The options in effect for the tsconfig `config` (`effective_options`), each
    `extends` entry of its chain found by `extended`, by its path unless given. A config
    that does not exist, such as the one the harness generates for a member with none,
    sets none but `nodenext` resolution, as the harness writes it
    (`run_typescript_delta.sh`). None where `config`, or a config of its chain, cannot be
    read (`_read`): its suffixes and aliases are unknown. Under the default lookup, by
    which `_patch` reads the chain, `_patch` then leaves the config as it is; under
    another, such as the compiler's, it can patch the config all the same."""
    if not os.path.isfile(config):
        return InEffect(None, config.parent, None, None, "nodenext", "nodenext", False)
    try:
        return _read(config, extended)[1]
    except (OSError, ValueError, ExtendsNotFollowed):
        return None


def _rebased(paths: dict[str, Any], from_dir: Path, to_dir: Path) -> dict[str, Any]:
    """Inherited `paths` entries, which resolve from the config that wrote
    them when no `baseUrl` is set, rewritten to resolve from `to_dir`."""
    if from_dir == to_dir:
        return dict(paths)
    out: dict[str, Any] = {}
    for key, targets in paths.items():
        if not isinstance(targets, list):
            out[key] = targets
            continue
        out[key] = [
            _relative(Path(os.path.normpath(from_dir / t)), to_dir, True)
            if isinstance(t, str) and not _has_config_dir(t) and not os.path.isabs(t)
            else t
            for t in targets
        ]
    return out


def _matched(spec: str, keys: Iterable[str]) -> bool:
    """Whether a `paths` key already takes `spec`: the key itself, or a
    pattern with one `*` whose prefix and suffix fit around it. TypeScript
    tries an exact key first and then the matching pattern with the longest
    prefix (`matchPatternOrExact`), so an added exact key would take the
    specifier from any of them. A key with two stars matches nothing."""
    for key in keys:
        prefix, star, suffix = key.partition("*")
        if not star:
            if key == spec:
                return True
        elif (
            "*" not in suffix
            and len(spec) >= len(prefix) + len(suffix)
            and spec.startswith(prefix)
            and spec.endswith(suffix)
        ):
            return True
    return False


def owner(cfg_dir: Path, packages: list[tuple[str, Path, dict[str, Any]]]) -> Path | None:
    """The directory of the innermost workspace package holding a config: the config's
    directory or one of its parents (`Path.parents`, which end at `.` for a relative
    one), built once for all the packages."""
    holding = {cfg_dir, *cfg_dir.parents}
    holders = [d for _n, d, _ in packages if d in holding]
    return max(holders, key=lambda d: len(d.parts), default=None)


def received(
    cfg_dir: Path, packages: list[tuple[str, Path, dict[str, Any]]]
) -> list[tuple[str, Path, dict[str, Any]]]:
    """The packages whose exports a config in `cfg_dir` is given aliases for: each but the
    innermost one holding it (`owner`). The aliases an alias in effect already matches
    are left out later, per specifier (`_patch`)."""
    own = owner(cfg_dir, packages)
    return [p for p in packages if p[1] != own]


def _patch(
    tsconfig: Path, root: Path, packages: list[tuple[str, Path, dict[str, Any]]], dry: bool
) -> bool:
    """Write the workspace entries into one tsconfig; whether it changed. The project's
    own is copied to its backup, a link as the link it is, and the patched one, which
    records the backup (`_original`), is a new file at its name: written through a link, it
    would change the file the link leads to, which another config can read and no backup
    here holds. Each is written in a directory of this call's own and then takes its name,
    the backup's in place of the empty file this call made there (`_reserved`), so no file
    of the project is written or removed. The call removes the directory when it ends, and
    the backup where it ends before the patched config records it. One a signal kills
    leaves them, with a whole config at its name, and no later call removes them."""
    cfg_dir = tsconfig.parent
    try:
        cfg, options = _read(tsconfig)
    except ExtendsNotFollowed as err:
        print(f"skip {tsconfig}: extends not followed ({err})", file=sys.stderr)
        return False
    except ValueError as err:  # not JSON, or a config of the chain not UTF-8
        print(f"skip {tsconfig}: {err}", file=sys.stderr)
        return False
    existing, existing_dir, base_url = options.paths, options.paths_dir, options.base_url
    paths = paths_for(cfg_dir, received(cfg_dir, packages), base_url)
    # a specifier an alias in effect matches keeps that alias
    paths = {k: v for k, v in paths.items() if not options.takes(k)}
    if not paths:
        return False
    if existing and base_url is None:
        existing = _rebased(existing, existing_dir, cfg_dir)
    if (co := cfg.get("compilerOptions")) is None:  # absent, or null, which tsc reads so
        co = cfg["compilerOptions"] = {}
    # the aliases already in effect win; the baseUrl in effect stays
    co["paths"] = {**paths, **(existing or {})}
    rel = os.path.relpath(tsconfig, root).replace(os.sep, "/")
    print(f"{rel}: +{len(paths)} paths")
    if dry:
        return False
    with tempfile.TemporaryDirectory(prefix=".scip-part.", dir=cfg_dir) as own:
        part = Path(own, tsconfig.name)
        made: Path | None = None
        try:
            if (backup := _original(tsconfig)) is None:  # else a killed pass's
                shutil.copy2(tsconfig, part, follow_symlinks=False)
                backup = made = _reserved(tsconfig)
                part.replace(backup)
            record = {"name": backup.name, "digest": _digest(backup), "written": ""}
            cfg[_BACKED_UP] = record
            part.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            record["written"] = _digest(part)
            part.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
            part.replace(tsconfig)
        except BaseException:
            if made is not None and _original(tsconfig) != made:
                made.unlink(missing_ok=True)
            raise
    return True


def _restore(tsconfig: Path) -> bool:
    """Put the project's config back where the one at `tsconfig` is a patched one
    (`_original`); whether it did. Any other stays as it is, one edited since it was patched
    with a note, as does whatever lies at a backup's name that no patched config records,
    which could be the project's."""
    if (backup := _original(tsconfig)) is None:
        if (record := _record(tsconfig)) is not None and not _as_patched(tsconfig, record):
            print(f"skip {tsconfig}: changed since it was patched", file=sys.stderr)
        return False
    backup.replace(tsconfig)
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("checkout")
    ap.add_argument(
        "--config",
        action="append",
        default=[],
        help="a tsconfig to patch, relative to the checkout (repeatable); "
        "default: every workspace package's tsconfig.json",
    )
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    root = Path(args.checkout).resolve()
    packages = workspace_packages(root)
    if args.config:
        configs = list(dict.fromkeys(Path(os.path.normpath(root / c)) for c in args.config))
    else:
        configs = [pkg_dir / "tsconfig.json" for _n, pkg_dir, _d in packages]
    changed = 0
    for tsconfig in configs:
        if args.restore:
            changed += _restore(tsconfig)
        elif tsconfig.exists():
            if _patch(tsconfig, root, packages, args.dry_run):
                changed += 1
            elif not args.dry_run:
                # a killed pass's patch, whose aliases the compiler would still read
                _restore(tsconfig)
    print(f"{'restored' if args.restore else 'patched'} {changed} tsconfig(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
