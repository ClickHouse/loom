"""The JVM import ladder (`jvm_imports`): the source root a Java or Kotlin file sits under,
the roots beside it and, from a test source set, the main ones, the files an import may
name, and Java's imports read from the tree and resolved through the ingest."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index.ingest_resolve import _LIVE_PATHS_CACHE, _resolve_lane_includes
from server.code.domain.extract import jvm_imports
from server.code.domain.extract.lang_java import (
    java_file_dialect,
    java_import_specs,
    java_imports,
    java_package,
    parse_java,
)
from server.code.domain.extract.treesitter import ParsedFile

TEST_FILE = "svc/src/test/java/com/acme/repo/UserRepositoryTest.java"
SOURCE = b"""package com.acme.repo;
import com.acme.model.User;
import static com.acme.util.Ids.next;
import static com.acme.util.Clock.*;
import com.acme.model.Outer.*;
import com.acme.other.*;
import java.util.List;
import org.springframework.jdbc.core.JdbcTemplate;
class UserRepositoryTest {}
"""
# the import texts with `static` dropped, as `java_imports` reads them
TEXTS = [
    "com.acme.model.User",
    "com.acme.util.Ids.next",
    "com.acme.util.Clock.*",
    "com.acme.model.Outer.*",
    "com.acme.other.*",
    "java.util.List",
    "org.springframework.jdbc.core.JdbcTemplate",
]
TEST_ROOTS = [
    "svc/src/test/java",
    "svc/src/test/kotlin",
    "svc/src/test/scala",
    "svc/src/main/java",
    "svc/src/main/kotlin",
    "svc/src/main/scala",
]
MAIN_USER = "svc/src/main/java/com/acme/model/User.java"
KOTLIN_IDS = "svc/src/main/kotlin/com/acme/util/Ids.kt"


def _parse(path: str, source: bytes) -> ParsedFile:
    pytest.importorskip("tree_sitter_java")
    return parse_java(path, source)


def _nodes(pf: ParsedFile, kind: str) -> list[Any]:
    out, stack = [], [pf.tree.root_node]
    while stack:
        n = stack.pop()
        if n.type == kind:
            out.append(n)
        stack.extend(reversed(n.children))
    return out


def test_source_root_takes_the_longest_package_tail() -> None:
    # Kotlin's layout for a pure Kotlin project leaves the common root package out
    assert jvm_imports.source_root(
        "app/src/main/kotlin/model/Item.kt", "com.acme.inventory.model"
    ) == ("app/src/main/kotlin", "com.acme.inventory")
    assert jvm_imports.source_root(
        "svc/src/main/java/com/acme/repo/UserRepository.java", "com.acme.repo"
    ) == ("svc/src/main/java", "")
    assert jvm_imports.source_root("com/acme/A.java", "com.acme") == ("", "")
    assert jvm_imports.source_root("Foo.java", "") == ("", "")
    # directories that end in none of the package: the whole package is left out
    assert jvm_imports.source_root("x/y/Foo.java", "com.acme") == ("x/y", "com.acme")


def test_roots_add_the_sibling_jvm_dirs_and_main_for_a_test_set() -> None:
    assert jvm_imports.roots("svc/src/test/java") == TEST_ROOTS
    assert jvm_imports.roots("app/src/main/kotlin") == [
        "app/src/main/kotlin",
        "app/src/main/java",
        "app/src/main/scala",
    ]
    assert jvm_imports.roots("src/integrationTest/kotlin") == [
        "src/integrationTest/kotlin",
        "src/integrationTest/java",
        "src/integrationTest/scala",
        "src/main/java",
        "src/main/kotlin",
        "src/main/scala",
    ]
    assert jvm_imports.roots("java") == ["java", "kotlin", "scala"]
    assert jvm_imports.roots("lib") == ["lib"]
    assert jvm_imports.roots("") == [""]
    # a set's directory that is no JVM language directory has no siblings and no main roots
    assert jvm_imports.roots("svc/src/test/resources") == ["svc/src/test/resources"]


def test_candidates_try_three_extensions_and_an_upper_case_parent() -> None:
    assert jvm_imports.wanted_paths("x/A.java", ["r/com/acme/Outer/Inner"], "java") == [
        "r/com/acme/Outer/Inner.java",
        "r/com/acme/Outer/Inner.kt",
        "r/com/acme/Outer/Inner.scala",
        "r/com/acme/Outer.java",
        "r/com/acme/Outer.kt",
        "r/com/acme/Outer.scala",
    ]
    # a lower-case parent is a package, never a file
    assert jvm_imports.wanted_paths("x/A.java", ["r/com/acme/util/slug"], "java") == [
        "r/com/acme/util/slug.java",
        "r/com/acme/util/slug.kt",
        "r/com/acme/util/slug.scala",
    ]
    # its own language's extension first
    assert jvm_imports.candidates("x/A.kt", "r/com/acme/Item", "kotlin") == [
        "r/com/acme/Item.kt",
        "r/com/acme/Item.java",
        "r/com/acme/Item.scala",
    ]
    # a `?` specifier climbs from the file's directory, nearest first, each extension in turn
    ladder = jvm_imports.candidates("legacy/A.java", "?com/acme/model/User", "java")
    assert ladder[:2] == ["legacy/com/acme/model/User.java", "com/acme/model/User.java"]
    assert ladder[2] == "legacy/com/acme/model/User.kt"


def test_platform_imports_name_nothing() -> None:
    for dotted in (
        "java.util.List",
        "javax.sql.DataSource",
        "jakarta.ws.rs.GET",
        "kotlin.collections.List",
        "kotlinx.coroutines.flow.Flow",
        "scala.collection.Seq",
        "android.os.Bundle",
        "androidx.compose.runtime.Composable",
    ):
        assert jvm_imports.is_platform(dotted), dotted
    # a library is no platform: a repository that is one resolves its own imports
    for dotted in ("org.springframework.jdbc.core.JdbcTemplate", "com.acme.javax.Bridge"):
        assert not jvm_imports.is_platform(dotted), dotted


def test_java_import_specs() -> None:
    pf = _parse(TEST_FILE, SOURCE)
    stems = (
        "com/acme/model/User",
        "com/acme/util/Ids",  # the static member import's class
        "com/acme/util/Clock",  # the static on-demand import names the class itself
        "com/acme/model/Outer",  # a class on-demand import names the class
        "org/springframework/jdbc/core/JdbcTemplate",  # no library skip list
    )  # `com.acme.other.*` names a package and `java.util.List` the platform: no file
    assert java_import_specs(pf) == [f"{r}/{stem}" for stem in stems for r in TEST_ROOTS]
    assert java_imports(pf) == TEXTS


def test_java_imports_under_a_root_level_error_read_as_on_a_clean_tree() -> None:
    head, _, rest = SOURCE.partition(b"\n")
    pf = _parse(TEST_FILE, head + b"\nclass A { switch (x) {\n" + rest)
    root = pf.tree.root_node
    assert root.type == "ERROR" and root.has_error  # recovery made the whole file one ERROR
    assert {n.parent.type for n in _nodes(pf, "import_declaration")} == {"ERROR"}
    assert java_imports(pf) == TEXTS
    assert java_import_specs(pf) == java_import_specs(_parse(TEST_FILE, SOURCE))


def test_a_tree_with_an_error_reads_every_node_for_its_imports() -> None:
    src = (
        b"package com.acme.app; import ${groupId}.Bar; import com.acme.other.Base; "
        b"class X extends Base {}"
    )
    pf = _parse("src/main/java/com/acme/app/X.java", src)
    assert pf.tree.root_node.has_error
    second = _nodes(pf, "import_declaration")[1]
    assert second.parent.type == "block" and second.parent.parent == pf.tree.root_node
    assert java_imports(pf) == ["$", "com.acme.other.Base"]
    driver = src.replace(b"com.acme.other.Base;", b"com.clickhouse.jdbc.ClickHouseDriver;")
    assert java_file_dialect(_parse("src/main/java/com/acme/app/X.java", driver)) == "clickhouse"


def test_an_import_in_a_block_of_a_clean_tree_is_not_read() -> None:
    # the grammar accepts an import as a statement, which javac rejects; a clean tree's
    # imports are the root's children
    pf = _parse("a/X.java", b"package a; class X { void f() { import a.b.C; } }")
    assert not pf.tree.root_node.has_error
    assert [n.parent.type for n in _nodes(pf, "import_declaration")] == ["block"]
    assert java_imports(pf) == []
    assert java_import_specs(pf) == []


def test_a_java_test_imports_a_main_class_and_a_kotlin_one() -> None:
    pf = _parse(TEST_FILE, SOURCE)
    present = {MAIN_USER, KOTLIN_IDS, "svc/src/main/java/com/acme/other/Helper.java"}
    assert jvm_imports.resolve_imports(TEST_FILE, java_import_specs(pf), present, "java") == [
        MAIN_USER,
        KOTLIN_IDS,
    ]  # the library's class and the package on-demand import resolve to nothing


def test_a_java_file_outside_its_package_directories() -> None:
    src = b"package com.acme.repo;\nimport com.acme.model.User;\nclass A {}\n"
    top = _parse("com/acme/repo/A.java", src)
    assert java_package(top) == "com.acme.repo"
    assert java_import_specs(top) == ["com/acme/model/User"]  # the repository root
    loose = _parse("legacy/A.java", src)
    assert java_import_specs(loose) == ["?com/acme/model/User"]  # never the root alone
    assert jvm_imports.wanted_paths(loose.path, java_import_specs(loose), "java")[:2] == [
        "legacy/com/acme/model/User.java",
        "com/acme/model/User.java",
    ]
    partial = _parse("src/acme/repo/A.java", src)
    assert java_import_specs(partial) == ["src/acme/model/User", "?com/acme/model/User"]
    present = {"legacy/com/acme/model/User.java"}
    assert jvm_imports.resolve_imports(loose.path, java_import_specs(loose), present, "java") == [
        "legacy/com/acme/model/User.java"
    ]
    # a file is no include of itself
    own = _parse("legacy/A.java", b"package com.acme.repo;\nimport com.acme.repo.A;\n")
    assert jvm_imports.resolve_imports(own.path, java_import_specs(own), {own.path}, "java") == []


class _LiveRepo:
    """A namespace whose live path set is the whole oracle: no probing read."""

    def __init__(self, paths: set[str]) -> None:
        self.paths = paths

    async def live_path_set(self, org: str, ns: str) -> set[str]:
        return set(self.paths)

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> list[str]:
        raise AssertionError("the live set answers")


class _ProbeRepo:
    """A namespace with no set read (a fake): the candidates are probed."""

    def __init__(self, paths: set[str]) -> None:
        self.paths = paths
        self.reads: list[list[str]] = []

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> list[str]:
        self.reads.append(paths)
        return [p for p in paths if p in self.paths]


def test_ingest_resolves_java_through_the_live_set() -> None:
    present = {MAIN_USER, KOTLIN_IDS}
    _LIVE_PATHS_CACHE.clear()
    try:
        pf = _parse(TEST_FILE, SOURCE)
        repo: Any = _LiveRepo(present)
        asyncio.run(_resolve_lane_includes(repo, "o", "n", pf))
        assert pf.includes == [MAIN_USER, KOTLIN_IDS]
    finally:
        _LIVE_PATHS_CACHE.clear()
    pf = _parse(TEST_FILE, SOURCE)
    probe = _ProbeRepo(present)
    asyncio.run(_resolve_lane_includes(probe, "o", "n", pf))  # type: ignore[arg-type]
    assert pf.includes == [MAIN_USER, KOTLIN_IDS]
    assert len(probe.reads) == 1 and MAIN_USER in probe.reads[0]
