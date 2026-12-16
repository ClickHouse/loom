"""jvm_roots.py: the build roots of a JVM tree, read from a commit, decide what a pass
builds, which sources a window re-reads and retires, and the note line that says what no
build covers. Each case is a committed git repository; the functions read it through
`git cat-file --batch`, and the CLI runs as the harness runs it."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from server.code.workers import scip_jvm_delta

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "jvm_roots.py"

_SPEC = importlib.util.spec_from_file_location("jvm_roots_under_test", _SCRIPT)
assert _SPEC and _SPEC.loader
jvm_roots = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = jvm_roots
_SPEC.loader.exec_module(jvm_roots)

_NOT_BUILT = "not built by this Loom version"


def _git(work: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "core.quotePath=false", *args],
        check=True,
        capture_output=True,
        input=data,
    ).stdout


def _write(work: Path, files: dict[str, str | bytes]) -> None:
    for rel, text in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text)


def _commit(work: Path, files: dict[str, str | bytes], gone: tuple[str, ...] = ()) -> str:
    """`files` written and `gone` removed in `work`, committed (the first call makes the
    repository); the commit."""
    if not work.exists():
        work.mkdir()
        _git(work, "init", "-q", "-b", "main")
    _write(work, files)
    for rel in gone:
        (work / rel).unlink()
    _git(work, "add", "-A")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
    return _git(work, "rev-parse", "HEAD").decode().strip()


def _names_of(out: bytes) -> list[str]:
    return [name.decode() for name in out.split(b"\0") if name]


def _paths(work: Path, commit: str) -> list[str]:
    """The commit's paths, as the harness lists them."""
    return _names_of(_git(work, "ls-tree", "-r", "-z", "--name-only", commit))


def _nul(path: Path, names: list[str]) -> Path:
    path.write_bytes(b"".join(name.encode() + b"\0" for name in names))
    return path


def _names(path: Path) -> list[str]:
    return _names_of(path.read_bytes())


class _Tree:
    """A committed repository with its roots, as the functions read it."""

    def __init__(self, tmp_path: Path, files: dict[str, str | bytes]) -> None:
        self.tmp, self.work = tmp_path, tmp_path / "repo"
        self._at(_commit(self.work, files))

    def _at(self, head: str) -> None:
        self.head, self.paths = head, _paths(self.work, head)
        with jvm_roots.CommitReader(str(self.work), head) as reader:
            self.roots = jvm_roots.find_roots(self.paths, reader.read)
        self.by_dir = jvm_roots.by_dir(self.roots)

    def window(
        self, files: dict[str, str | bytes], gone: tuple[str, ...] = ()
    ) -> tuple[list[str], list[str]]:
        """`expand` over a commit that writes `files` and deletes `gone`; the tree moves
        to that commit."""
        base = self.head
        self._at(_commit(self.work, files, gone))
        changed, deleted = (
            _names_of(
                _git(
                    self.work,
                    "diff",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    f"--diff-filter={f}",
                    base,
                    self.head,
                )
            )
            for f in "dD"
        )
        return jvm_roots.expand(self.by_dir, self.paths, changed, deleted)

    def cli(
        self, command: str, *args: str, kept: list[str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """The CLI command over the commit's paths (and `kept`, when given), as the
        harness runs it; `roots` writes `roots.bin`, which the other commands read."""
        common: list[str] = []
        if command != "touched":
            common += ["--paths", str(_nul(self.tmp / "tracked_all.txt", self.paths))]
        if kept is not None:
            common += ["--kept", str(_nul(self.tmp / "kept.txt", sorted(kept, key=str.encode)))]
        if command in ("roots", "langs"):
            common += ["--repo", str(self.work), "--commit", self.head]
        if command == "roots":
            common += ["--out", str(self.tmp / "roots.bin")]
        elif command in ("expand", "modules", "touched"):
            common += ["--roots", str(self.tmp / "roots.bin")]
        return subprocess.run(
            [sys.executable, str(_SCRIPT), command, *common, *args], capture_output=True, text=True
        )

    def lines(self, kept: list[str] | None = None) -> list[str]:
        done = self.cli("roots", kept=kept)
        assert done.returncode == 0, done.stderr
        return done.stdout.splitlines()

    def listed(self, command: str, kept: list[str] | None = None) -> list[str]:
        """What `sources` or `modules` writes, after `roots` wrote the roots."""
        self.lines(kept)
        out = self.tmp / f"{command}.txt"
        done = self.cli(command, "--out", str(out), kept=kept)
        assert done.returncode == 0, done.stderr
        return _names(out)

    def expanded(
        self, changed: list[str], deleted: list[str], kept: list[str] | None = None
    ) -> tuple[list[str], list[str]]:
        """What the CLI's `expand` rewrites the two lists to, after `roots`."""
        self.lines(kept)
        files = _nul(self.tmp / "changed.txt", changed), _nul(self.tmp / "deleted.txt", deleted)
        done = self.cli("expand", "--changed", str(files[0]), "--deleted", str(files[1]), kept=kept)
        assert done.returncode == 0, done.stderr
        return _names(files[0]), _names(files[1])

    def touched(self, names: list[str], kept: list[str] | None = None) -> list[str]:
        """What `touched` writes for the list `names`, after `roots`."""
        self.lines(kept)
        out = self.tmp / "built.bin"
        done = self.cli(
            "touched", "--list", str(_nul(self.tmp / "list.txt", names)), "--out", str(out)
        )
        assert done.returncode == 0, done.stderr
        return _names(out)

    def langs(self, root: str) -> str:
        """What `langs` prints for the maven root at `root`."""
        done = self.cli("langs", "--root", root)
        assert done.returncode == 0, done.stderr
        return done.stdout


def _pom(name: str) -> str:
    return f"<project><artifactId>{name}</artifactId></project>\n"


def _reactor(name: str, *modules: str, profile: tuple[str, ...] = ()) -> str:
    """A pom whose default reactor lists `modules`, and whose one profile adds `profile`."""
    listed = "".join(f"<module>{m}</module>" for m in modules)
    added = "".join(f"<module>{m}</module>" for m in profile)
    return (
        f"<project><artifactId>{name}</artifactId><modules>{listed}</modules>"
        f"<profiles><profile><id>p</id><modules>{added}</modules></profile></profiles>"
        "</project>\n"
    )


def test_top_most_root(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _reactor("r", "a"),
            "a/pom.xml": _pom("a"),
            "a/src/main/java/A.java": "class A {}\n",
        },
    )
    assert tree.roots == [jvm_roots.Root("maven", ".", "")]
    assert tree.listed("modules") == [".", "a"]


def test_src_segment_is_never_a_root(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "src/test/resources/proj/pom.xml": _pom("p")})
    assert tree.roots == [jvm_roots.Root("maven", ".", "")]
    assert tree.listed("modules") == ["."]


def test_sibling_roots(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"svc/pom.xml": _pom("svc"), "lib/pom.xml": _pom("lib")})
    assert [(r.tool, r.dir) for r in tree.roots] == [("maven", "lib"), ("maven", "svc")]


@pytest.mark.parametrize(
    ("files", "root", "lines"),
    [
        (
            {"pom.xml": _pom("r"), "build.gradle": "plugins {}\n"},
            jvm_roots.Root("maven", ".", ""),
            [">> jvm root skipped: ./ (gradle: maven takes this directory)"],
        ),
        (
            {"build.gradle": "plugins {}\n", "build.sbt": "x\n"},
            jvm_roots.Root("gradle", ".", _NOT_BUILT),
            [
                f">> jvm root skipped: ./ (gradle: {_NOT_BUILT})",
                ">> jvm root skipped: ./ (sbt: gradle takes this directory)",
            ],
        ),
    ],
)
def test_tool_precedence(
    tmp_path: Path, files: dict[str, str | bytes], root: tuple[str, str, str], lines: list[str]
) -> None:
    """The first of TOOLS takes a directory, whether it builds or is skipped."""
    tree = _Tree(tmp_path, files)
    assert tree.roots == [root]
    assert tree.lines() == lines


def test_reactor_dirs(tmp_path: Path) -> None:
    """A root's default reactor: a module listed as a directory or as a pom file, a module
    of a module, and a Maven 4 subproject, in the POM namespace or none. A module only a
    profile adds, one outside the root, one with no tracked pom.xml and the modules of a
    pom that does not parse are left out."""
    r = (
        '<project xmlns="http://maven.apache.org/POM/4.0.0"><artifactId>r</artifactId>'
        "<modules><module> j </module><module>k/pom.xml</module><module>../out</module>"
        "<module>nopom</module><module>bad</module></modules>"
        "<profiles><profile><modules><module>p</module></modules></profile></profiles>"
        "</project>\n"
    )
    k = (
        '<project xmlns="http://maven.apache.org/POM/4.1.0"><artifactId>k</artifactId>'
        "<subprojects><subproject>m4</subproject></subprojects></project>\n"
    )
    tree = _Tree(
        tmp_path,
        {
            "r/pom.xml": r,
            "r/j/pom.xml": _reactor("j", "deep"),
            "r/j/deep/pom.xml": _pom("deep"),
            "r/k/pom.xml": k,
            "r/k/m4/pom.xml": _pom("m4"),
            "r/p/pom.xml": _pom("p"),
            "r/nopom/README.md": "no pom\n",
            "r/bad/pom.xml": "<project><modules><module>c</module></modules>",
            "r/bad/c/pom.xml": _pom("c"),
            "out/pom.xml": _pom("out"),
        },
    )
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        reactor = jvm_roots.reactor_dirs(jvm_roots.Root("maven", "r", ""), tree.paths, reader.read)
    assert reactor == {"r", "r/j", "r/j/deep", "r/k", "r/k/m4", "r/bad"}


def test_langs_default_reactor(tmp_path: Path) -> None:
    """`langs` names the languages of the sources outside resources whose deepest pom is
    in the root's default reactor, which picks scip-java (Java) or a plain Maven build
    (Scala alone): a module listed in `<modules>`, as a directory or a pom file, or in
    Maven 4's `<subprojects>` counts, and one only a profile adds or outside the root
    does not. A root pom that does not parse counts its own directory alone."""
    java, scala = "class J {}\n", "object S\n"
    m4 = (
        '<project xmlns="http://maven.apache.org/POM/4.1.0"><artifactId>{}</artifactId>'
        "<subprojects><subproject>next</subproject></subprojects></project>\n"
    )
    files: dict[str, str | bytes] = {
        # Java in `core`, Scala only in a profile's module
        "a/pom.xml": _reactor("a", "core", profile=("extra",)),
        "a/core/pom.xml": _pom("core"),
        "a/core/src/main/java/J.java": java,
        "a/extra/pom.xml": _pom("extra"),
        "a/extra/src/main/scala/S.scala": scala,
        # Java in a Maven 4 subproject
        "b/pom.xml": m4.format("b"),
        "b/next/pom.xml": _pom("next"),
        "b/next/src/main/java/J.java": java,
        # Java only in a profile's module and outside the root
        "c/pom.xml": _reactor("c", "../outside", profile=("extra",)),
        "c/extra/pom.xml": _pom("extra"),
        "c/extra/src/main/java/J.java": java,
        "outside/pom.xml": _pom("outside"),
        "outside/src/main/java/O.java": java,
        # Scala alone in `core`, listed by its pom file
        "d/pom.xml": _reactor("d", "core/pom.xml"),
        "d/core/pom.xml": _pom("core"),
        "d/core/src/main/scala/S.scala": scala,
        # both, Scala's suffix in capitals
        "e/pom.xml": _reactor("e", "core"),
        "e/core/pom.xml": _pom("core"),
        "e/core/src/main/java/J.java": java,
        "e/core/src/main/scala/S.SCALA": scala,
        # Scala in `core`, Java only as a test resource
        "f/pom.xml": _reactor("f", "core"),
        "f/core/pom.xml": _pom("core"),
        "f/core/src/main/scala/S.scala": scala,
        "f/core/src/test/resources/Fixture.java": java,
        # Scala in `core`, Java in a directory of `core` no source set holds
        "g/pom.xml": _reactor("g", "core"),
        "g/core/pom.xml": _pom("core"),
        "g/core/src/main/scala/S.scala": scala,
        "g/core/docs/Example.java": java,
        # a root pom that does not parse: its own directory's Java counts, `core`'s not
        "h/pom.xml": "<project><modules><module>core</module></modules>",
        "h/A.java": java,
        "h/core/pom.xml": _pom("core"),
        "h/core/src/main/scala/S.scala": scala,
    }
    tree = _Tree(tmp_path, files)
    assert {d: tree.langs(d) for d in "abcdefgh"} == {
        "a": "java\n",
        "b": "java\n",
        "c": "",
        "d": "scala\n",
        "e": "java scala\n",
        "f": "scala\n",
        "g": "java scala\n",
        "h": "java\n",
    }


def test_maven_root_with_neither_language_skipped(tmp_path: Path) -> None:
    """A Maven root whose default reactor holds no Java or Scala source outside resources
    while it owns one is skipped, since no build of it would write a document: Java only
    in a profile's module, or Kotlin and Java only as a resource. Its sources move to the
    deletions, and the note line names it. A root with Scala alone builds."""
    skip = "no Java or Scala source in its default reactor"
    tree = _Tree(
        tmp_path,
        {
            "e/pom.xml": _reactor("e", profile=("extra",)),
            "e/extra/pom.xml": _pom("extra"),
            "e/extra/src/main/java/E.java": "class E {}\n",
            "k/pom.xml": _pom("k"),
            "k/src/main/kotlin/K.kt": "class K\n",
            "k/src/main/resources/Gen.java": "class Gen {}\n",
            "s/pom.xml": _pom("s"),
            "s/src/main/scala/S.scala": "object S\n",
        },
    )
    assert tree.roots == [
        jvm_roots.Root("maven", "e", skip),
        jvm_roots.Root("maven", "k", skip),
        jvm_roots.Root("maven", "s", ""),
    ]
    assert tree.lines() == [
        f">> jvm root skipped: e (maven: {skip})",
        f">> jvm root skipped: k (maven: {skip})",
        f">> jvm: sources left out of the build: e (maven: {skip}); k (maven: {skip})",
    ]
    assert _names(tmp_path / "roots.bin") == [
        *("maven", "e", f"skip:{skip}"),
        *("maven", "k", f"skip:{skip}"),
        *("maven", "s", "build"),
    ]
    assert tree.langs("e") == ""
    assert tree.window({"e/extra/src/main/java/E.java": "class E { int n; }\n"}) == (
        [],
        ["e/extra/src/main/java/E.java"],
    )


def test_a_file_named_like_a_language_is_no_source_of_the_reactor(tmp_path: Path) -> None:
    """Files named `java` and `scala` at the top, with no suffix, are no sources, as
    `is_source` has it: a root whose only Java is a resource is skipped beside them."""
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _pom("r"),
            "java": "not a source\n",
            "SCALA": "not a source\n",
            "src/main/resources/Gen.java": "class Gen {}\n",
        },
    )
    assert tree.roots == [
        jvm_roots.Root("maven", ".", "no Java or Scala source in its default reactor")
    ]
    assert tree.langs(".") == ""


@pytest.mark.parametrize(
    ("path", "resource"),
    [
        ("a/src/test/resources/F.java", True),
        ("src/main/resources/x/G.kt", True),
        ("src/main/java/A.java", False),
        ("resources/A.java", False),
        ("a/src/resources/A.java", False),
        ("a/src/main/resources", False),
    ],
)
def test_is_resource(path: str, resource: bool) -> None:
    assert jvm_roots.is_resource(path) is resource


def test_touched(tmp_path: Path) -> None:
    """`touched` names each root that builds and owns a listed path, once and in byte
    order: never a skipped root, and nothing for a path under no root (`tools/Gen.java`)."""
    java = "class X {}\n"
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("svc"),
            "svc/src/main/java/S.java": java,
            "svc/src/main/java/T.java": java,
            "lib/pom.xml": _pom("lib"),
            "lib/src/main/java/L.java": java,
            "g/build.gradle": "plugins {}\n",
            "g/G.java": java,
            "doc/pom.xml": _pom("doc"),
            "doc/D.java": java,
        },
    )
    listed = [
        "svc/src/main/java/T.java",
        "g/G.java",
        "tools/Gen.java",
        "svc/src/main/java/S.java",
        "lib/src/main/java/L.java",
    ]
    assert tree.touched(listed) == ["maven", "lib", "maven", "svc"]
    assert jvm_roots.touched(tree.by_dir, listed) == [
        jvm_roots.Root("maven", "lib", ""),
        jvm_roots.Root("maven", "svc", ""),
    ]
    assert tree.touched([]) == []


def test_modules_only(tmp_path: Path) -> None:
    """`modules --only` lists the modules of the roots a pass built alone; a list that is
    not `touched`'s is a usage error."""
    java = "class X {}\n"
    tree = _Tree(
        tmp_path,
        {
            "a/pom.xml": _reactor("a", "sub"),
            "a/sub/pom.xml": _pom("sub"),
            "a/sub/src/main/java/S.java": java,
            "b/pom.xml": _pom("b"),
            "b/src/main/java/B.java": java,
        },
    )
    tree.lines()
    out = tmp_path / "modules.txt"
    built = _nul(tmp_path / "built.bin", ["maven", "a"])
    done = tree.cli("modules", "--out", str(out), "--only", str(built))
    assert done.returncode == 0, done.stderr
    assert _names(out) == ["a", "a/sub"]
    bad = _nul(tmp_path / "bad.bin", ["a"])
    done = tree.cli("modules", "--out", str(out), "--only", str(bad))
    assert done.returncode == 2
    assert "not a list of built roots" in done.stderr


def test_gradle_root_not_built_yet(tmp_path: Path) -> None:
    """A Gradle root is skipped; a pom below it is no module, and its source is still a
    source of a full run, which retires it since no build documents it."""
    tree = _Tree(
        tmp_path,
        {
            "settings.gradle.kts": 'rootProject.name = "x"\n',
            "app/src/main/java/A.java": "class A {}\n",
            "lib/pom.xml": _pom("lib"),
        },
    )
    assert tree.roots == [jvm_roots.Root("gradle", ".", _NOT_BUILT)]
    assert tree.listed("sources") == ["app/src/main/java/A.java"]
    assert tree.listed("modules") == []


_A_ROOT = {
    "pom.xml": _pom("r"),
    "a/pom.xml": _pom("a"),
    "a/src/main/java/A.java": "class A {}\n",
    "b/src/main/scala/B.scala": "object B\n",
    "README.md": "r\n",
}


def test_build_file_change_expands(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({"a/pom.xml": _pom("a2")}) == (
        ["a/src/main/java/A.java", "b/src/main/scala/B.scala"],
        [],
    )


@pytest.mark.parametrize("changed", [".mvn/maven.config", "a/.mvn/maven.config", "a/mvnw"])
def test_mvn_dir_change_expands(tmp_path: Path, changed: str) -> None:
    """A module builds in its own directory, where Maven finds that directory's `.mvn/`
    and scip-java its `mvnw`: each is a build file of the root, at any depth."""
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({changed: "-T2\n"}) == (
        ["a/src/main/java/A.java", "b/src/main/scala/B.scala"],
        [],
    )


_SIBLINGS: dict[str, str | bytes] = {
    "parent/pom.xml": _pom("parent"),
    "app/pom.xml": _pom("app"),
    "app/src/main/java/A.java": "class A {}\n",
    "lib/pom.xml": _pom("lib"),
    "lib/src/main/scala/L.scala": "object L\n",
    "g/build.gradle": "x\n",
    "g/src/main/java/G.java": "class G {}\n",
}


@pytest.mark.parametrize("deleted", [False, True])
def test_a_parent_pom_in_a_directory_of_its_own_re_reads_every_maven_root(
    tmp_path: Path, deleted: bool
) -> None:
    """`app` can name `parent/pom.xml` by `<relativePath>`, with no pom above both, so
    `parent` is a root that owns no source: a change to its pom re-reads every Maven root
    that builds, since only their poms tell which of them read it. The skipped Gradle
    root is not re-read."""
    tree = _Tree(tmp_path, _SIBLINGS)
    window = (
        tree.window({}, gone=("parent/pom.xml",))
        if deleted
        else tree.window({"parent/pom.xml": _pom("parent2")})
    )
    assert window == (["app/src/main/java/A.java", "lib/src/main/scala/L.scala"], [])


def test_a_mvn_dir_above_the_roots_re_reads_every_maven_root(tmp_path: Path) -> None:
    """The launcher finds `.mvn/` by walking up from the directory it builds in, so a
    `.mvn/` that no root holds reaches every Maven root."""
    tree = _Tree(tmp_path, {**_SIBLINGS, ".mvn/maven.config": "-T2\n"})
    assert tree.window({".mvn/maven.config": "-T4\n"}) == (
        ["app/src/main/java/A.java", "lib/src/main/scala/L.scala"],
        [],
    )


@pytest.mark.parametrize("pom", ["lib/pom.xml", "g/sub/pom.xml"])
def test_any_pom_re_reads_every_maven_root(tmp_path: Path, pom: str) -> None:
    """`app` can name a pom inside a root that owns sources by `<relativePath>` as it can
    one in a directory of its own, whether that root builds (`lib`) or is skipped (`g`):
    a change to any pom re-reads every Maven root that builds, and the skipped root's
    unchanged source is not re-read."""
    tree = _Tree(tmp_path, _SIBLINGS)
    assert tree.window({pom: _pom("lib2")}) == (
        ["app/src/main/java/A.java", "lib/src/main/scala/L.scala"],
        [],
    )


@pytest.mark.parametrize("changed", ["lib/.mvn/maven.config", "lib/mvnw"])
def test_a_root_s_wrapper_or_mvn_dir_re_reads_that_root_alone(tmp_path: Path, changed: str) -> None:
    """The launcher finds `.mvn/` by walking up from the directory it builds in, and
    scip-java runs that directory's `mvnw`: no build of another root reaches them."""
    tree = _Tree(tmp_path, _SIBLINGS)
    assert tree.window({changed: "-T2\n"}) == (["lib/src/main/scala/L.scala"], [])


def test_a_change_outside_the_build_files_expands_nothing(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({"README.md": "r2\n", "a/notes.txt": "n\n"}) == ([], [])


def test_deleted_root_file_retires(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "old/pom.xml": _pom("old"),
            "old/src/main/java/O.java": "class O {}\n",
            "svc/pom.xml": _pom("s"),
        },
    )
    assert tree.window({}, gone=("old/pom.xml",)) == ([], ["old/src/main/java/O.java"])


def test_a_deleted_top_pom_rebuilds_the_roots_below_it(tmp_path: Path) -> None:
    """The root pom is gone and no root holds the top: `a` is a root of its own now,
    whose build no longer has the old root's pom as its parent, so its unchanged source
    is re-read; the source under no root retires."""
    tree = _Tree(tmp_path, _A_ROOT)
    assert tree.window({}, gone=("pom.xml",)) == (
        ["a/src/main/java/A.java"],
        ["b/src/main/scala/B.scala"],
    )


def test_a_pom_deleted_beside_a_gradle_file_retires_the_root(tmp_path: Path) -> None:
    """The Maven root is a Gradle root now, which is skipped: the sources Maven built
    retire, though no source and no Gradle file changed."""
    tree = _Tree(
        tmp_path,
        {
            "pom.xml": _pom("r"),
            "build.gradle": "x\n",
            "src/main/java/A.java": "class A {}\n",
        },
    )
    assert tree.window({}, gone=("pom.xml",)) == ([], ["src/main/java/A.java"])


def test_a_gradle_root_added_above_a_maven_root_retires_its_sources(tmp_path: Path) -> None:
    """`svc` is no root once a Gradle root holds the top, so its sources retire."""
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/S.java": "class S {}\n",
            "README.md": "r\n",
        },
    )
    assert tree.window({"settings.gradle": "x\n"}) == ([], ["svc/src/main/java/S.java"])


def test_a_gradle_file_beside_a_maven_root_re_reads_it(tmp_path: Path) -> None:
    """Maven still builds the directory: its sources are re-read, not retired."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "src/main/java/A.java": "class A {}\n"})
    assert tree.window({"build.gradle": "x\n"}) == (["src/main/java/A.java"], [])


def test_source_under_skipped_root_retired(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "g/build.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    assert tree.window({"g/src/main/java/G.java": "class G { int n; }\n"}) == (
        [],
        ["g/src/main/java/G.java"],
    )


def test_case_insensitive_suffix(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "README.md": "r\n"})
    assert tree.window({"a/src/main/java/Upper.JAVA": "class Upper {}\n"}) == (
        ["a/src/main/java/Upper.JAVA"],
        [],
    )


def test_left_out_line(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "tools/Gen.java": "class Gen {}\n",
        },
    )
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        ">> jvm: sources left out of the build: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: tools/Gen.java)"
    ]


def test_left_out_line_names_a_skipped_root(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/settings.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    assert tree.lines() == [
        f">> jvm root skipped: g (gradle: {_NOT_BUILT})",
        f">> jvm: sources left out of the build: g (gradle: {_NOT_BUILT})",
    ]


def test_newline_in_name(tmp_path: Path) -> None:
    """A name holding a newline is carried whole through the CLI's lists."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("r"), "README.md": "r\n"})
    weird = "a/src/main/java/we\nird.java"
    assert tree.window({weird: "class W {}\n"}) == ([weird], [])
    assert tree.expanded([weird], []) == ([weird], [])


def test_a_name_never_breaks_its_line(tmp_path: Path) -> None:
    """A root directory or a source under no root whose name holds a line break prints
    escaped: a crafted name forges no note line, and the worker reads none."""
    forged = f"{jvm_roots.NOTHING_BUILT}y"
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            f"g\r{forged}/build.gradle": "x\n",
            f"g\r{forged}/src/main/java/G.java": "class G {}\n",
            f"!/x\n{forged}.java": "class X {}\n",
        },
    )
    root = f"g\\r{forged} (gradle: {_NOT_BUILT})"
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        f">> jvm root skipped: {root}",
        f">> jvm: sources left out of the build: {root}; 1 source in no build root (no "
        f"pom.xml, Gradle or sbt build file above it; first: !/x\\n{forged}.java)",
    ]
    assert scip_jvm_delta._note(done.stdout) is None


def test_shown_prints_a_directory_as_the_roots_lines_do(tmp_path: Path) -> None:
    """The harness prints a module's directory through `shown`: one line a directory,
    in the list's order, escaped as the roots step escapes a name."""
    forged = f"x\n{jvm_roots.NOTHING_BUILT}y"
    listed = tmp_path / "modules.txt"
    listed.write_bytes(b"".join(d + b"\0" for d in (b".", forged.encode(), b"\x80", b"a/b")))
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "shown", "--list", str(listed)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["./", f"x\\n{jvm_roots.NOTHING_BUILT}y", "\\udc80", "a/b"]


def test_reads_the_commit_not_the_worktree(tmp_path: Path) -> None:
    """The reader gives the committed file, not the worktree's edit, and roots come from
    the commit's paths, not an untracked root file."""
    tree = _Tree(tmp_path, {"pom.xml": _pom("committed")})
    (tree.work / "pom.xml").write_text(_pom("edited"))
    (tree.work / "build.sbt").write_text("x\n")
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        assert reader.read("pom.xml") == _pom("committed")
    assert tree.lines() == []
    assert _names(tmp_path / "roots.bin") == ["maven", ".", "build"]


def test_nothing_built_line(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path, {"settings.gradle.kts": "x\n", "app/src/main/java/A.java": "class A {}\n"}
    )
    assert tree.lines() == [
        f">> jvm root skipped: ./ (gradle: {_NOT_BUILT})",
        f">> jvm: no build root builds this tree: ./ (gradle: {_NOT_BUILT})",
    ]


def test_nothing_built_line_names_five(tmp_path: Path) -> None:
    files: dict[str, str | bytes] = {f"g{n}/build.gradle": "x\n" for n in range(1, 8)}
    files |= {f"g{n}/src/main/java/A{n}.java": "class A {}\n" for n in range(1, 8)}
    files |= {"tools/Main.java": "class M {}\n", "tools/Gen.java": "class G {}\n"}
    lines = _Tree(tmp_path, files).lines()
    assert lines[:7] == [f">> jvm root skipped: g{n} (gradle: {_NOT_BUILT})" for n in range(1, 8)]
    assert lines[7:] == [
        ">> jvm: no build root builds this tree: "
        + "; ".join(f"g{n} (gradle: {_NOT_BUILT})" for n in range(1, 6))
        + "; and 2 more roots; 2 sources in no build root (no pom.xml, Gradle or sbt build "
        "file above them; first: tools/Gen.java)"
    ]


def test_nothing_built_line_without_a_root(tmp_path: Path) -> None:
    """A tree whose last pom was deleted, or a Mill build: no root at all."""
    tree = _Tree(tmp_path, {"mod/src/main/java/A.java": "class A {}\n", "README.md": "r\n"})
    assert tree.roots == []
    done = tree.cli("roots")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        ">> jvm: no build root builds this tree: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: mod/src/main/java/A.java)"
    ]
    assert tree.listed("sources") == ["mod/src/main/java/A.java"]
    assert tree.window({"mod/src/main/java/A.java": "class A { int n; }\n"}) == (
        [],
        ["mod/src/main/java/A.java"],
    )


def test_no_nothing_built_line_when_a_root_builds(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/build.gradle": "x\n",
            "g/src/main/java/G.java": "class G {}\n",
        },
    )
    lines = tree.lines()
    assert not any(line.startswith(jvm_roots.NOTHING_BUILT) for line in lines)
    assert lines[-1] == f">> jvm: sources left out of the build: g (gradle: {_NOT_BUILT})"


def test_no_note_line_without_a_source(tmp_path: Path) -> None:
    tree = _Tree(tmp_path, {"g/settings.gradle": "x\n", "README.md": "r\n"})
    assert tree.lines() == [f">> jvm root skipped: g (gradle: {_NOT_BUILT})"]


def test_no_left_out_line_when_every_source_builds(tmp_path: Path) -> None:
    tree = _Tree(
        tmp_path,
        {
            "svc/pom.xml": _pom("s"),
            "svc/src/main/java/A.java": "class A {}\n",
            "g/build.gradle": "x\n",
        },
    )
    assert tree.lines() == [f">> jvm root skipped: g (gradle: {_NOT_BUILT})"]


def test_note_lines_are_the_ones_the_worker_reads() -> None:
    assert jvm_roots.NOTHING_BUILT == scip_jvm_delta.NOTHING_BUILT
    assert jvm_roots.LEFT_OUT == scip_jvm_delta.LEFT_OUT


def test_reader_starts_one_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """300 poms read through one reader start one `git cat-file --batch` process."""
    files: dict[str, str | bytes] = {"pom.xml": _pom("r")}
    files |= {f"m{n}/pom.xml": _pom(f"m{n}") for n in range(300)}
    tree = _Tree(tmp_path, files)
    wrap, log = tmp_path / "git-bin", tmp_path / "git.log"
    wrap.mkdir()
    real = shutil.which("git")
    assert real
    (wrap / "git").write_text(f'#!/usr/bin/env bash\necho "$*" >>"{log}"\nexec "{real}" "$@"\n')
    (wrap / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrap}{os.pathsep}{os.environ['PATH']}")
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        texts = [reader.read(f"m{n}/pom.xml") for n in range(300)]
    assert texts == [_pom(f"m{n}") for n in range(300)]
    assert [line for line in log.read_text().splitlines() if "cat-file" in line] == [
        f"-C {tree.work} cat-file --batch"
    ]


def test_reader_missing_and_large(tmp_path: Path) -> None:
    """A missing path and a blob above 1 MiB read as None, and the stream stays in step:
    the next read gives the small file."""
    big = b"<project>" + b" " * (2 << 20) + b"</project>\n"
    tree = _Tree(tmp_path, {"pom.xml": big, "small/pom.xml": _pom("small")})
    with jvm_roots.CommitReader(str(tree.work), tree.head) as reader:
        got = [reader.read(p) for p in ("missing/pom.xml", "pom.xml", "small/pom.xml")]
    assert got == [None, None, _pom("small")]


@pytest.mark.parametrize("bad", ["no paths", "unreadable paths"])
def test_usage_error(tmp_path: Path, bad: str) -> None:
    args = ["--repo", str(tmp_path), "--commit", "HEAD", "--out", str(tmp_path / "roots.bin")]
    if bad == "unreadable paths":
        args += ["--paths", str(tmp_path / "none")]
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "roots", *args], capture_output=True, text=True
    )
    assert done.returncode == 2
    if bad == "unreadable paths":
        assert done.stderr.startswith(f"jvm_roots: cannot read {tmp_path / 'none'}")


_KEPT_TREE: dict[str, str | bytes] = {
    "app/pom.xml": _pom("app"),
    "app/src/main/java/A.java": "class A {}\n",
    "tools/pom.xml": _pom("tools"),
    "tools/sub/pom.xml": _pom("sub"),
    "tools/src/main/java/T.java": "class T {}\n",
    "vendor/lib/V.java": "class V {}\n",
}


def test_kept_sources_only(tmp_path: Path) -> None:
    """A source the entry refuses is no source: `tools` owns none, so no line names it
    and no pass builds it, and the source under no root is in no note; a window that
    changes the refused source re-reads nothing. Roots come from every tracked path, the refused ones too."""
    tree = _Tree(tmp_path, _KEPT_TREE)
    kept = [p for p in tree.paths if p not in ("tools/src/main/java/T.java", "vendor/lib/V.java")]
    roots = ["maven", "app", "build", "maven", "tools", "build"]  # tools/sub is no root
    assert tree.lines(kept) == []
    assert _names(tmp_path / "roots.bin") == roots
    assert tree.listed("sources", kept) == ["app/src/main/java/A.java"]
    assert tree.expanded(["tools/src/main/java/T.java"], [], kept) == ([], [])
    assert tree.touched(tree.listed("sources", kept), kept) == ["maven", "app"]
    tree.lines([p for p in kept if p != "tools/pom.xml"])  # a refused pom is still a root
    assert _names(tmp_path / "roots.bin") == roots
    assert tree.lines() == [
        ">> jvm: sources left out of the build: 1 source in no build root (no pom.xml, "
        "Gradle or sbt build file above it; first: vendor/lib/V.java)"
    ]


def test_kept_leaves_deletions_alone(tmp_path: Path) -> None:
    """The list holds paths at the head, which a deleted path never is: a deletion of
    a source the list cannot name passes through."""
    tree = _Tree(tmp_path, _KEPT_TREE)
    assert tree.window({}, gone=("tools/src/main/java/T.java",)) == (
        [],
        ["tools/src/main/java/T.java"],
    )
    kept = [p for p in tree.paths if p != "vendor/lib/V.java"]
    assert tree.expanded([], ["tools/src/main/java/T.java"], kept) == (
        [],
        ["tools/src/main/java/T.java"],
    )


def test_lists_are_in_byte_order(tmp_path: Path) -> None:
    """`sources` writes byte order whatever order it reads: `\\x80/A.java`, a name that
    is not UTF-8, sorts before `é/E.java` by its bytes and after it as text."""
    names = [b"\x80/A.java", "é/E.java".encode(), b"a/B.java", b"a/a.java", b"a-b/C.java"]
    paths = tmp_path / "paths.txt"
    paths.write_bytes(b"".join(name + b"\0" for name in sorted(names, reverse=True)))
    out = tmp_path / "sources.txt"
    done = subprocess.run(
        [sys.executable, str(_SCRIPT), "sources", "--paths", str(paths), "--out", str(out)],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    c_locale = {**os.environ, "LC_ALL": "C"}
    sorted_by_c = subprocess.run(
        ["sort", "-z"], input=paths.read_bytes(), capture_output=True, check=True, env=c_locale
    ).stdout
    assert out.read_bytes() == sorted_by_c
    kept = tmp_path / "sorted-kept.txt"
    kept.write_bytes(sorted_by_c)
    common = subprocess.run(
        ["comm", "-z", "-12", str(out), str(kept)], capture_output=True, check=True, env=c_locale
    ).stdout
    assert common == sorted_by_c
