#!/usr/bin/env python3
"""The build roots of a JVM tree at one commit, and what a pass builds, re-reads and
retires because of them.

A build root is a directory that holds a root file of a build tool (`pom.xml`, a Gradle
settings or build script, `build.sbt`) and has no ancestor directory holding one of any
tool: roots are top-most across tools. A directory with a path segment named `src` is
never a root, so a test project or a sample a build keeps as data is never built. A root
builds or is skipped with a reason, and a source belongs to the deepest root above it, or
to none. A source no root that builds owns gets no compiler rows: the harness retires it.

Every list read or written is NUL-separated, as `lib.sh` `git_paths` writes them, and every
list written is in byte order (`LC_ALL=C sort -z`), so the harness reads it with `comm -z`.
`--kept FILE` names the tracked paths the entry keeps: a source not on it is dropped from
the paths and from the window's changed list as they are read, so it belongs to no root,
re-reads none and counts in no note line. Deletions are not filtered (the list holds paths
at the commit, which a deleted path never is), and build files stay, so roots are found
from every tracked path. Without `--kept` every source is kept. The commit is read through
git, never a worktree, so roots and the window are known before any tree exists.

    jvm_roots.py roots --repo DIR --commit SHA --paths FILE [--kept FILE] --out FILE
    jvm_roots.py expand --roots FILE --paths FILE [--kept FILE] --changed FILE --deleted FILE
    jvm_roots.py sources --paths FILE [--kept FILE] --out FILE
    jvm_roots.py modules --roots FILE --paths FILE [--kept FILE] --out FILE
    jvm_roots.py shown --list FILE

Exit 0, or 2 for a usage error or an unreadable list (`jvm_roots: <message>` on stderr).
Standard library only.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from types import TracebackType
from typing import IO, NamedTuple

TOOLS: tuple[str, ...] = ("maven", "gradle", "sbt")  # scip-java's own detection order
ROOT_FILES: dict[str, tuple[str, ...]] = {
    "maven": ("pom.xml",),
    "gradle": ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"),
    "sbt": ("build.sbt",),
}
ROOT_FILE_TOOL: dict[str, str] = {name: tool for tool in TOOLS for name in ROOT_FILES[tool]}
SUFFIXES: tuple[str, ...] = (".java", ".scala")
BUILT: frozenset[str] = frozenset({"maven"})
NOT_BUILT = "not built by this Loom version"
READ_LIMIT = 1 << 20  # a larger blob reads as None (CommitReader applies it)


class Root(NamedTuple):
    tool: str
    dir: str  # "." for the repository root
    skip: str  # "" when the root builds


def is_source(path: str) -> bool:
    return path.lower().endswith(SUFFIXES)


def owner(roots: Mapping[str, Root], path: str) -> Root | None:
    """The deepest root whose dir holds `path` ("." holds every path); `roots` by dir."""
    d = path
    while d:
        d = d.rpartition("/")[0]
        if (root := roots.get(d or ".")) is not None:
            return root
    return None


def _bytes(path: str) -> bytes:
    """A name's bytes, the order every list is written in; a name that is not UTF-8 (a
    hand-written kept list) keeps its own bytes."""
    return path.encode("utf-8", "surrogateescape")


def _under(path: str, dirs: Container[str]) -> bool:
    """Whether a directory in `dirs` holds `path` ("." holds every path)."""
    parts = path.split("/")
    return "." in dirs or any("/".join(parts[:i]) in dirs for i in range(1, len(parts)))


def find_roots(paths: Iterable[str], read: Callable[[str], str | None]) -> list[Root]:
    """Top-most roots across tools, sorted by dir. A directory holding root files of
    several tools takes the first of TOOLS. `read(path)` gives a tracked file's text
    at the commit, or None, for a rule that reads a build file; these rules read none."""
    candidates: dict[str, set[str]] = {}
    for path in paths:
        d, _, base = path.rpartition("/")
        tool = ROOT_FILE_TOOL.get(base)
        if tool is not None and "src" not in d.split("/"):
            candidates.setdefault(d or ".", set()).add(tool)
    found = []
    for d, tools in candidates.items():
        if d != "." and _under(d, candidates):
            continue
        tool = next(t for t in TOOLS if t in tools)
        found.append(Root(tool, d, "" if tool in BUILT else NOT_BUILT))
    return sorted(found, key=lambda root: _bytes(root.dir))


# The note lines run_jvm_delta.sh prints, which the worker reads (scip_jvm_delta.NOTES).
NOTHING_BUILT = ">> jvm: no build root builds this tree: "
LEFT_OUT = ">> jvm: sources left out of the build: "
# not a setting: the skipped roots a note line names before it counts the rest
NAMED_ROOTS = 5


class ListError(Exception):
    """A list or the commit that cannot be read: exit 2."""


class CommitReader:
    """Tracked files' text at one commit, through one `git cat-file --batch` process
    started on the first read: a large tree has thousands of build files, and one git
    process per file would spend most of a pass starting git. It only reads, so it runs
    where the repository's `.git` is read-only."""

    def __init__(self, repo: str, commit: str) -> None:
        self._repo, self._commit = repo, commit
        self._git: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> CommitReader:
        return self

    def __exit__(
        self, kind: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None
    ) -> None:
        if self._git is not None:
            self._git.communicate()  # closes its input; git ends at the end of it

    def _pipes(self) -> tuple[IO[bytes], IO[bytes]]:
        if self._git is None:
            try:
                self._git = subprocess.Popen(
                    ["git", "-C", self._repo, "cat-file", "--batch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                )
            except OSError as e:
                raise ListError(f"cannot start git: {e}") from e
        assert self._git.stdin is not None and self._git.stdout is not None
        return self._git.stdin, self._git.stdout

    def read(self, path: str) -> str | None:
        """`path`'s text at the commit; None when the commit has no blob there, the blob
        is above READ_LIMIT (read and dropped, so the stream stays in step), or the name
        holds a newline, which a batch line cannot carry and no build file's name does."""
        if "\n" in path:
            return None
        stdin, stdout = self._pipes()
        try:
            stdin.write(f"{self._commit}:{path}\n".encode("utf-8", "surrogateescape"))
            stdin.flush()
        except OSError as e:
            raise ListError(f"git cat-file in {self._repo} stopped: {e}") from e
        header = stdout.readline()
        if not header.endswith(b"\n"):
            raise ListError(f"git cat-file in {self._repo} stopped reading {self._commit}")
        fields = header.split()
        # "<oid> <type> <size>"; any other line ("<name> missing", "ambiguous") has no body
        if len(fields) != 3 or not fields[2].isdigit():
            return None
        size = int(fields[2])
        keep = size <= READ_LIMIT and fields[1] == b"blob"
        body, got = b"", 0
        for left in range(size + 1, 0, -READ_LIMIT):  # the body and its closing newline
            chunk = stdout.read(min(left, READ_LIMIT))
            got += len(chunk)
            body += chunk if keep else b""
        if got != size + 1:
            raise ListError(f"git cat-file in {self._repo} stopped reading {self._commit}:{path}")
        return body[:size].decode("utf-8", "replace") if keep else None


def printed(name: str) -> str:
    """A name as a line prints it: a character that is not printable as its escape
    (`\\n`), so no name breaks its line."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in name)


def shown(d: str) -> str:
    """A root's directory as every line prints it: `./` for the repository root."""
    return "./" if d == "." else printed(d)


def by_dir(roots: Iterable[Root]) -> dict[str, Root]:
    return {root.dir: root for root in roots}


def is_maven_file(path: str) -> bool:
    """Whether Maven reads `path` from where it lies: a pom, which a module outside its
    directory can name as its parent by `<relativePath>`; a wrapper, which scip-java runs
    in the directory it builds; a file under a `.mvn/` directory, which the launcher finds
    by walking up from that directory."""
    d, _, base = path.rpartition("/")
    return base in ("pom.xml", "mvnw") or ".mvn" in d.split("/")


def is_build_file(root: Root, path: str) -> bool:
    """Whether a change to `path` can change what `root`'s build compiles."""
    return root.tool == "maven" and is_maven_file(path)


def expand(
    roots: Mapping[str, Root], paths: Sequence[str], changed: Sequence[str], deleted: Sequence[str]
) -> tuple[list[str], list[str]]:
    """The window's sources, (changed, deleted), each sorted and unique; `roots` and
    `paths` are at the window's head. A changed or deleted build file re-reads every source
    of its root, and so does a root file of any tool in the root's own directory: it can
    change the root's tool (a pom.xml deleted beside a build.gradle) or make the root the
    owner of sources another root built (a build.gradle added above a Maven root). A
    Maven file outside every root that owns a source (a parent pom in a directory of its
    own, which a module names by `<relativePath>`, or a `.mvn/` above the roots) re-reads
    every Maven root that builds: only their poms tell which of them read it. A deleted
    root file that no root at the head holds took its build away: every source under its
    directory is re-read, so a root below it now builds its own sources from the new top,
    and a source no building root owns retires."""
    gone_files = set(deleted)
    out_changed = {p for p in changed if is_source(p)}
    out_deleted = {p for p in deleted if is_source(p)}
    rebuilt: set[str] = set()  # the dirs of the roots a build file re-reads
    gone: set[str] = set()  # the dirs whose build went away
    maven_at: set[str] = set()  # the dirs of the roots holding a changed Maven file, "" none
    for path in (*changed, *deleted):
        d, _, base = path.rpartition("/")
        root = owner(roots, path)
        if is_maven_file(path):
            maven_at.add("" if root is None else root.dir)
        if root is not None and (
            is_build_file(root, path) or (base in ROOT_FILE_TOOL and (d or ".") == root.dir)
        ):
            rebuilt.add(root.dir)
        elif root is None and path in gone_files and base in ROOT_FILE_TOOL:
            gone.add(d or ".")
    if rebuilt or gone or maven_at:
        owned = [(path, owner(roots, path)) for path in paths if is_source(path)]
        if not maven_at <= {root.dir for _, root in owned if root is not None}:
            rebuilt.update(r.dir for r in roots.values() if r.tool == "maven" and not r.skip)
        out_changed.update(
            path
            for path, root in owned
            if (root is not None and root.dir in rebuilt) or _under(path, gone)
        )
    for path in out_changed:
        root = owner(roots, path)
        if root is None or root.skip:
            out_deleted.add(path)
    return sorted(out_changed - out_deleted, key=_bytes), sorted(out_deleted, key=_bytes)


def sources(paths: Iterable[str]) -> list[str]:
    """Every tracked source, a full run's change list: the harness retires each one no
    build documents, under a skipped root or under none."""
    return sorted((p for p in paths if is_source(p)), key=_bytes)


def modules(roots: Mapping[str, Root], paths: Iterable[str]) -> list[str]:
    """The directories of the pom.xml files under a maven root that builds, sorted by
    bytes; a directory with a `src` segment is left out."""
    dirs: set[str] = set()
    for path in paths:
        d, _, base = path.rpartition("/")
        if base != "pom.xml" or "src" in d.split("/"):
            continue
        root = owner(roots, path)
        if root is not None and root.tool == "maven" and not root.skip:
            dirs.add(d or ".")
    return sorted(dirs, key=_bytes)


def _count(n: int, one: str, many: str) -> str:
    return f"1 {one}" if n == 1 else f"{n} {many}"


def note_line(roots: Mapping[str, Root], paths: Iterable[str]) -> str:
    """The one summary line of what no build covers, or "": the nothing-built line when
    no root that builds owns a source, the left-out line when one does. Its entries are
    the skipped roots that own a source, in dir order, and the sources under no root."""
    built, skipped, homeless = False, set[str](), list[str]()
    for path in sources(paths):
        root = owner(roots, path)
        if root is None:
            homeless.append(path)
        elif root.skip:
            skipped.add(root.dir)
        else:
            built = True
    named = sorted(skipped, key=_bytes)
    entries = [f"{shown(d)} ({roots[d].tool}: {roots[d].skip})" for d in named[:NAMED_ROOTS]]
    if len(named) > NAMED_ROOTS:
        entries.append(f"and {_count(len(named) - NAMED_ROOTS, 'more root', 'more roots')}")
    if homeless:
        above = "it" if len(homeless) == 1 else "them"
        entries.append(
            f"{_count(len(homeless), 'source', 'sources')} in no build root (no pom.xml, "
            f"Gradle or sbt build file above {above}; first: {printed(homeless[0])})"
        )
    if not entries:
        return ""
    return (LEFT_OUT if built else NOTHING_BUILT) + "; ".join(entries)


def root_lines(roots: Sequence[Root], paths: Sequence[str]) -> Iterator[str]:
    """What `roots` prints: a line per skipped root and per other tool's root file in a
    root's directory, in dir order, then the note line when one applies."""
    tracked = set(paths)
    for root in roots:
        skipped = f">> jvm root skipped: {shown(root.dir)}"
        if root.skip:
            yield f"{skipped} ({root.tool}: {root.skip})"
        prefix = "" if root.dir == "." else root.dir + "/"
        for tool in TOOLS:
            if tool != root.tool and any(prefix + name in tracked for name in ROOT_FILES[tool]):
                yield f"{skipped} ({tool}: {root.tool} takes this directory)"
    if line := note_line(by_dir(roots), paths):
        yield line


def _read_list(file: str) -> list[str]:
    try:
        with open(file, "rb") as f:
            data = f.read()
    except OSError as e:
        raise ListError(f"cannot read {file}: {e.strerror}") from e
    return [name.decode("utf-8", "surrogateescape") for name in data.split(b"\0") if name]


def _write_list(file: str, names: Iterable[str]) -> None:
    try:
        with open(file, "wb") as f:
            f.write(b"".join(_bytes(name) + b"\0" for name in names))
    except OSError as e:
        raise ListError(f"cannot write {file}: {e.strerror}") from e


def _keeps(args: argparse.Namespace) -> Callable[[str], bool]:
    """Whether a path stays: every path but a source the `--kept` list lacks."""
    if args.kept is None:
        return lambda _: True
    kept = frozenset(_read_list(args.kept))
    return lambda path: path in kept or not is_source(path)


def _tracked(args: argparse.Namespace) -> list[str]:
    return list(filter(_keeps(args), _read_list(args.paths)))


def _read_roots(file: str) -> dict[str, Root]:
    """`roots`'s records: `tool\\0dir\\0status\\0`, status `build` or `skip:<reason>`."""
    fields = _read_list(file)
    if len(fields) % 3:
        raise ListError(f"{file}: not a list of roots")
    roots = []
    for tool, d, status in zip(fields[::3], fields[1::3], fields[2::3], strict=True):
        if tool not in TOOLS or (status != "build" and not status.startswith("skip:")):
            raise ListError(f"{file}: not a list of roots")
        roots.append(Root(tool, d, status.removeprefix("skip:") if status != "build" else ""))
    return by_dir(roots)


def _roots(args: argparse.Namespace) -> None:
    paths = _tracked(args)
    with CommitReader(args.repo, args.commit) as reader:
        roots = find_roots(paths, reader.read)
    records = (
        (root.tool, root.dir, f"skip:{root.skip}" if root.skip else "build") for root in roots
    )
    _write_list(args.out, (field for record in records for field in record))
    for line in root_lines(roots, paths):
        print(line)


def _expand(args: argparse.Namespace) -> None:
    keeps = _keeps(args)
    paths, changed = (list(filter(keeps, _read_list(f))) for f in (args.paths, args.changed))
    out_changed, out_deleted = expand(
        _read_roots(args.roots), paths, changed, _read_list(args.deleted)
    )
    _write_list(args.changed, out_changed)
    _write_list(args.deleted, out_deleted)


def _sources(args: argparse.Namespace) -> None:
    _write_list(args.out, sources(_tracked(args)))


def _modules(args: argparse.Namespace) -> None:
    _write_list(args.out, modules(_read_roots(args.roots), _tracked(args)))


def _shown(args: argparse.Namespace) -> None:
    """Each directory of the list as a line prints it, one a line, in the list's order."""
    for d in _read_list(args.list):
        print(shown(d))


def _parser() -> argparse.ArgumentParser:
    tracked = argparse.ArgumentParser(add_help=False)
    tracked.add_argument("--paths", required=True, help="every tracked path at the commit")
    tracked.add_argument("--kept", help="the tracked paths the entry keeps")
    parser = argparse.ArgumentParser(prog="jvm_roots", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("roots", parents=[tracked])
    command.add_argument("--repo", required=True)
    command.add_argument("--commit", required=True)
    command.add_argument("--out", required=True)
    command.set_defaults(run=_roots)
    command = commands.add_parser("expand", parents=[tracked])
    command.add_argument("--roots", required=True)
    command.add_argument("--changed", required=True)
    command.add_argument("--deleted", required=True)
    command.set_defaults(run=_expand)
    command = commands.add_parser("sources", parents=[tracked])
    command.add_argument("--out", required=True)
    command.set_defaults(run=_sources)
    command = commands.add_parser("modules", parents=[tracked])
    command.add_argument("--roots", required=True)
    command.add_argument("--out", required=True)
    command.set_defaults(run=_modules)
    command = commands.add_parser("shown")
    command.add_argument("--list", required=True, help="directories, as modules writes them")
    command.set_defaults(run=_shown)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # a name's printable characters print as UTF-8, whatever the locale's encoding
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except ListError as e:
        print(f"jvm_roots: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
