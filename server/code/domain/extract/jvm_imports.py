"""Where a Java or Kotlin import names a repository file: the source root a file sits
under, the JVM source roots beside it and, from a test source set, the main ones, and the
files an imported class may be in.

A Gradle, Maven or sbt source set keeps each language in its own directory
(`src/main/java`, `src/main/kotlin`, `src/main/scala`), and a test set (`src/test/...`)
compiles against the main set, so an import is tried under the importing file's own root,
the JVM roots beside it and, from a set other than `main`, the main roots. A class lives in
a file named after it in any of the three languages, the importing file's own first. The
platforms' own packages name no repository file.
"""

from __future__ import annotations

from server.code.domain.extract.lane_units import ancestor_candidates

# The packages of the JVM platforms and their standard libraries: an import of one names
# no repository file
PLATFORM_PREFIXES: tuple[str, ...] = (
    "java.",
    "javax.",
    "jakarta.",
    "kotlin.",
    "kotlinx.",
    "scala.",
    "android.",
    "androidx.",
)
# The mark of a specifier tried under the file's directory and each ancestor: the class's
# full package path, for a file whose directories leave out the head of its package
ANY_ROOT = "?"
# The source directories of a Gradle, Maven or sbt source set
LANG_DIRS: tuple[str, ...] = ("java", "kotlin", "scala")
# The files an import tries, its own language's first
EXTENSIONS: dict[str, tuple[str, ...]] = {
    "java": (".java", ".kt", ".scala"),
    "kotlin": (".kt", ".java", ".scala"),
}
# The source set every other one (`test`, `testFixtures`, `integrationTest`) compiles against
_MAIN = "main"


def is_platform(dotted: str) -> bool:
    """Whether a dotted package or class name is the platforms' own (`java.util.List`)."""
    return dotted.startswith(PLATFORM_PREFIXES)


def source_root(path: str, package: str) -> tuple[str, str]:
    """(root, left out): the directory before the longest tail of the file's package its
    directories end in, '' for the repository root, and the package's head that tail
    leaves, '' when the directories hold the whole package. Kotlin's layout for a pure
    Kotlin project leaves the common root package out: `src/main/kotlin/model/Item.kt` in
    `com.acme.model` → (`src/main/kotlin`, `com.acme`)."""
    dirs = path.split("/")[:-1]
    parts = package.split(".") if package else []
    tail = next(  # a tail of no segments always matches
        k
        for k in range(min(len(dirs), len(parts)), -1, -1)
        if dirs[len(dirs) - k :] == parts[len(parts) - k :]
    )
    return "/".join(dirs[: len(dirs) - tail]), ".".join(parts[: len(parts) - tail])


def roots(root: str) -> list[str]:
    """The source roots an import from under `root` is tried in, in order: `root` itself
    ('' is the repository root); for a root that is a JVM language directory, the other
    two beside it; and for one of a source set other than `main` (`src/test/java`), the
    three main roots (`src/main/java`, `src/main/kotlin`, `src/main/scala`)."""
    parts = root.split("/")
    if parts[-1] not in LANG_DIRS:
        return [root]
    heads = ["/".join(parts[:-1])]
    if len(parts) >= 3 and parts[-3] == "src" and parts[-2] != _MAIN:
        heads.append("/".join([*parts[:-2], _MAIN]))
    out = dict.fromkeys([root])
    for head in heads:
        out.update(dict.fromkeys(f"{head}/{d}" if head else d for d in LANG_DIRS))
    return list(out)


def _under(rs: list[str], stem: str) -> list[str]:
    return [f"{r}/{stem}" if r else stem for r in rs]


def import_specs(path: str, package: str, dotted: str) -> list[str]:
    """The include specifiers of the class `dotted` names, imported by the file at `path`
    in `package`: the class's path stem under each of `roots`. When the file's directories
    leave out its package's head, an import under that head drops it from the stem, and
    the full stem follows, marked for the ancestor ladder, for a class whose file keeps its
    whole package path."""
    stem = dotted.replace(".", "/")
    root, left_out = source_root(path, package)
    if not left_out:
        return _under(roots(root), stem)
    specs: list[str] = []
    if dotted.startswith(head := f"{left_out}."):
        specs = _under(roots(root), dotted[len(head) :].replace(".", "/"))
    return [*specs, f"{ANY_ROOT}{stem}"]


def candidates(from_path: str, spec: str, lang: str) -> list[str]:
    """The repository paths a specifier may name, in the extensions of `lang`'s order: the
    class's own file, then the file of the name before it when that name starts upper-case
    (a nested class, a member of an object; a lower-case name is a package, never a file);
    for a `?` specifier, the class's file under the importing file's directory, each
    ancestor and the root, nearest first."""
    exts = EXTENSIONS[lang]
    if spec.startswith(ANY_ROOT):
        stem = spec[len(ANY_ROOT) :]
        return [c for ext in exts for c in ancestor_candidates(from_path, stem + ext)]
    parent = spec.rpartition("/")[0]
    stems = (spec, parent) if parent.rpartition("/")[2][:1].isupper() else (spec,)
    return [f"{s}{ext}" for s in stems for ext in exts]


def wanted_paths(from_path: str, specs: list[str], lang: str) -> list[str]:
    """Every repository path the imports may name, for one membership read."""
    out: dict[str, None] = {}
    for spec in specs:
        out.update(dict.fromkeys(candidates(from_path, spec, lang)))
    return list(out)


def resolve_imports(from_path: str, specs: list[str], present: set[str], lang: str) -> list[str]:
    """The indexed files the imports name: per specifier, the first of its candidates
    `present` holds, unless that is the importing file itself; a class of a library
    resolves to nothing."""
    out: dict[str, None] = {}
    for spec in specs:
        hit = next((c for c in candidates(from_path, spec, lang) if c in present), None)
        if hit and hit != from_path:
            out[hit] = None
    return list(out)


__all__ = [
    "ANY_ROOT",
    "EXTENSIONS",
    "LANG_DIRS",
    "PLATFORM_PREFIXES",
    "candidates",
    "import_specs",
    "is_platform",
    "resolve_imports",
    "roots",
    "source_root",
    "wanted_paths",
]
