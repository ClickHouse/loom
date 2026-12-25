"""Caller ownership in C++ indexes without enclosing ranges."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.unit.test_scip_to_delta_cli import _pb
from tests.unit.test_scip_to_delta_skip import _converter


def _calls(tmp_path: Path, src: str, encoding: int = 1, *, typed: bool = False):
    pb = _pb()
    index = pb.Index()
    doc = index.documents.add(relative_path="a.cpp", language="cpp", position_encoding=encoding)
    source = "int target() { return 1; }\n" + src + "\n"
    for row, line in enumerate(source.splitlines()):
        for m in re.finditer(r"\b(target|idle|real|save)\b", line):
            name = m[0]
            prefix = line[: m.start()]
            col = {
                0: len(prefix.encode()),
                1: len(prefix.encode()),
                2: len(prefix.encode("utf-16-le")) // 2,
                3: len(prefix),
            }[encoding]
            occ = doc.occurrences.add(
                symbol=f"cxx . . $ {name}(a81648bb8024aece).",
                symbol_roles=int(row == 0 or name != "target"),
            )
            if typed and row:
                occ.single_line_range.line = row
                occ.single_line_range.start_character = col
                occ.single_line_range.end_character = col + len(name)
            else:
                occ.range.extend([row, col, col + len(name)])
    (tmp_path / "a.cpp").write_text(source)
    path = tmp_path / "index.scip"
    path.write_bytes(index.SerializeToString())
    result = _converter().convert(str(path), None, [], "a" * 40, "", source_root=str(tmp_path))
    assert not result.get("skipped_files")
    return [
        (e["from_qualified_name"], e["to_qualified_name"], e["line"])
        for e in result["files"][0]["edges"]
    ]


@pytest.mark.parametrize("typed", [False, True])
def test_cpp_global_after_function(tmp_path: Path, typed: bool) -> None:
    assert _calls(
        tmp_path,
        "void idle() {}\nint x = target();\nint real() {\n return target();\n}",
        typed=typed,
    ) == [("real", "target", 5)]


@pytest.mark.parametrize("encoding", [0, 1, 2, 3])
def test_shared_line_after_non_ascii(tmp_path: Path, encoding: int) -> None:
    src = "/* 🦊 */ void idle() {} int x = target(); int real() { return target(); }"
    assert _calls(tmp_path, src, encoding) == [("real", "target", 2)]


@pytest.mark.parametrize(
    "src",
    [
        "void save() { auto p = &target; }",
        "void save() { auto p = target; }",
        "void save() { submit(target); }",
        "void save() { auto cb = [] { return target(); }; }",
        "void idle();\nint x=target();",
    ],
)
def test_cpp_non_calls_and_nested_scopes(tmp_path: Path, src: str) -> None:
    assert _calls(tmp_path, src) == []


def test_cpp_nested_and_direct_on_shared_line(tmp_path: Path) -> None:
    src = "void idle() {} int real() { auto f=[] {return 0;}; return submit(target()); }"
    assert _calls(tmp_path, src) == [("real", "target", 2)]
