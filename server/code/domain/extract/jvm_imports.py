"""Where a Java or Kotlin import names a repository file: the source root a file sits
under, the JVM source roots beside it and, from a test source set, the main ones, and the
files an imported class may be in; and the files a type name a Java file does not declare
can come from (F1, `TypeOrigins`).

A Gradle, Maven or sbt source set keeps each language in its own directory
(`src/main/java`, `src/main/kotlin`, `src/main/scala`), and a test set (`src/test/...`)
compiles against the main set, so an import is tried under the importing file's own root,
the JVM roots beside it and, from a set other than `main`, the main roots. A class lives in
a file named after it in any of the three languages, the importing file's own first. The
platforms' own packages name no repository file.

A type name binds repository-wide only to a type declared in a file the name can come from:
the files its single-type import resolved to; for a name no import binds and no implicit
import gives, a file named after it in the file's own package or in a package or class the
file imports on demand. Java resolves a simple name to its own package ahead of every
on-demand import, and a public top-level type lives in a file of its name, so a library's
on-demand import never makes a repository class of another package the answer. A file whose
tree has a syntax error allows no file: each rule proves that no import says otherwise,
and error recovery can leave an import's tokens outside every `import_declaration`.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

from server.code.domain.extract.lane_units import ancestor_candidates, dotted_scope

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
# The public top-level types of package java.lang in Java SE 21, which every Java file
# imports. Generated, not hand-picked: `jimage list` over the java.base module of a JDK 21
# for the `java/lang/<Name>.class` entries, then the types `javap -public` prints as public.
# Nested types are left out.
JAVA_LANG_TYPES: frozenset[str] = frozenset(
    "AbstractMethodError Appendable ArithmeticException ArrayIndexOutOfBoundsException "
    "ArrayStoreException AssertionError AutoCloseable Boolean BootstrapMethodError Byte "
    "Character CharSequence Class ClassCastException ClassCircularityError ClassFormatError "
    "ClassLoader ClassNotFoundException ClassValue Cloneable CloneNotSupportedException "
    "Comparable Deprecated Double Enum EnumConstantNotPresentException Error Exception "
    "ExceptionInInitializerError Float FunctionalInterface IllegalAccessError "
    "IllegalAccessException IllegalArgumentException IllegalCallerException "
    "IllegalMonitorStateException IllegalStateException IllegalThreadStateException "
    "IncompatibleClassChangeError IndexOutOfBoundsException InheritableThreadLocal "
    "InstantiationError InstantiationException Integer InternalError InterruptedException "
    "Iterable LayerInstantiationException LinkageError Long MatchException Math Module "
    "ModuleLayer NegativeArraySizeException NoClassDefFoundError NoSuchFieldError "
    "NoSuchFieldException NoSuchMethodError NoSuchMethodException NullPointerException Number "
    "NumberFormatException Object OutOfMemoryError Override Package Process ProcessBuilder "
    "ProcessHandle Readable Record ReflectiveOperationException Runnable Runtime "
    "RuntimeException RuntimePermission SafeVarargs ScopedValue SecurityException "
    "SecurityManager Short StackOverflowError StackTraceElement StackWalker StrictMath String "
    "StringBuffer StringBuilder StringIndexOutOfBoundsException StringTemplate "
    "SuppressWarnings System Thread ThreadDeath ThreadGroup ThreadLocal Throwable "
    "TypeNotPresentException UnknownError UnsatisfiedLinkError UnsupportedClassVersionError "
    "UnsupportedOperationException VerifyError VirtualMachineError Void "
    "WrongThreadException".split()
)
# The types a file of each language imports without naming them
IMPLICIT_TYPES: dict[str, frozenset[str]] = {"java": JAVA_LANG_TYPES}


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


@dataclass(frozen=True)
class JvmImport:
    """One import as F1 reads it: the simple name it binds ('' for an on-demand import),
    the class it names or the package or class an on-demand import opens, and its include
    specifiers (`import_specs`), none for a platform import."""

    name: str
    dotted: str
    specs: tuple[str, ...]


class TypeOrigins:
    """F1 for one file: of the repository candidates of a type name the file does not
    declare, those declared in a file the name can come from; none when the file's tree
    has a syntax error, where an import can be invisible. Every test is a set lookup over
    the file's own imports and package and the live path set."""

    __slots__ = (
        "_allowed",
        "_by_name",
        "_from",
        "_has_error",
        "_includes",
        "_lang",
        "_opened",
        "_package",
        "_present",
    )

    def __init__(
        self,
        from_path: str,
        lang: str,
        packages: Sequence[str],
        imports: Sequence[JvmImport],
        includes: Collection[str],
        present: Collection[str],
        *,
        has_error: bool,
    ) -> None:
        self._from = from_path
        self._lang = lang
        self._has_error = has_error
        self._includes = frozenset(includes)
        self._present = present
        # the single-type imports by the name they bind
        self._by_name: dict[str, list[JvmImport]] = {}
        for imp in imports:
            if imp.name:
                self._by_name.setdefault(imp.name, []).append(imp)
        # the packages and classes whose members a name no import binds may be: the file's
        # own package, then each on-demand import a repository file may hold
        self._package = packages[0] if packages else ""
        self._opened = [self._package, *(i.dotted for i in imports if not i.name and i.specs)]
        self._allowed: dict[str, frozenset[str]] = {}

    def _files(self, name: str) -> list[str]:
        """The files `name` can come from: those its single-type imports resolved to; for a
        name no import binds and no implicit import gives, the files named after it in the
        own package or an on-demand import's package or class."""
        if self._has_error:
            return []
        bound = self._by_name.get(name)
        if bound is not None:
            return [
                c
                for imp in bound
                for spec in imp.specs
                for c in candidates(self._from, spec, self._lang)
                if c in self._includes
            ]
        if name in IMPLICIT_TYPES[self._lang]:
            return []
        return [
            c
            for d in self._opened
            for spec in import_specs(self._from, self._package, f"{d}.{name}" if d else name)
            for c in candidates(self._from, spec, self._lang)
            if c in self._present
        ]

    def candidates(
        self, name: str, cands: list[tuple[str, str, str]]
    ) -> list[tuple[str, str, str]]:
        """Of `cands` (symbol id, qualified name, kind), those whose file scope (the text
        before the first `::`) is the scope of a file `name` can come from."""
        allowed = self._allowed.get(name)
        if allowed is None:
            allowed = self._allowed[name] = frozenset(dotted_scope(p) for p in self._files(name))
        return [c for c in cands if c[1].partition("::")[0] in allowed]


__all__ = [
    "ANY_ROOT",
    "EXTENSIONS",
    "IMPLICIT_TYPES",
    "JAVA_LANG_TYPES",
    "LANG_DIRS",
    "PLATFORM_PREFIXES",
    "JvmImport",
    "TypeOrigins",
    "candidates",
    "import_specs",
    "is_platform",
    "resolve_imports",
    "roots",
    "source_root",
    "wanted_paths",
]
