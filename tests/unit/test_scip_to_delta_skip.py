"""A document that fails to decode or convert is skipped, not fatal: it is named once on
stderr, listed in the delta's `skipped_files` and counted in its stats and summary line,
and the rest of the index converts. `--stop-on-failed-document` (the harness's
SCIP_STOP_ON_FAILED_DOCUMENT=1) fails the run on it instead. An index whose records
cannot be read to the end still fails (test_scip_to_delta_cli.py's
`test_a_failed_conversion_leaves_no_delta_file`)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.unit.test_scip_to_delta_cli import (
    _CONVERTER,
    _FACTORY_SRC,
    _add_doc,
    _factory_index,
    _fn,
    _pb,
)

_MARK = b"ZZBADUTF8ZZ"
_LIB = _CONVERTER.parent / "lib.sh"


def _index_with(tmp_path: Path, bad_symbol: str) -> Path:
    """src/a.cpp and src/bad.cpp, each defining one function."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, "src/a.cpp", [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "src/bad.cpp", [(_fn(bad_symbol, "bb"), 0)], [])
    out = tmp_path / "index.scip"
    out.write_bytes(index.SerializeToString())
    return out


def _bad_utf8_index(tmp_path: Path) -> Path:
    index = _index_with(tmp_path, _MARK.decode())
    raw = index.read_bytes()
    assert raw.count(_MARK) == 1
    # same length, so every length prefix still holds; python-protobuf refuses the string
    index.write_bytes(raw.replace(_MARK, b"\xff\xfe" + _MARK[2:]))
    return index


def _run(index: Path, out: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_CONVERTER), "--index", str(index), "--commit", "h" * 40]
        + ["--source-root", "", "--full", "--dry-run", str(out), *extra],
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_document_with_a_string_that_is_not_utf8_is_skipped_and_listed(
    tmp_path: Path,
) -> None:
    out = tmp_path / "delta.json"
    proc = _run(_bad_utf8_index(tmp_path), out)
    assert proc.returncode == 0, proc.stderr
    delta = json.loads(out.read_text())
    assert [f["path"] for f in delta["files"]] == ["src/a.cpp"]
    assert delta["skipped_files"] == ["src/bad.cpp"]
    assert delta["stats"]["skipped_failed"] == 1
    assert delta["delta_version"] == 2
    assert "1 failed documents skipped" in proc.stdout
    # named once, though several passes over the index read it
    assert proc.stderr.count("warning: skipped document 'src/bad.cpp'") == 1, proc.stderr


def test_the_switch_stops_the_run_on_a_failed_document(tmp_path: Path) -> None:
    out = tmp_path / "delta.json"
    proc = _run(_bad_utf8_index(tmp_path), out, "--stop-on-failed-document")
    assert proc.returncode != 0
    assert "DecodeError" in proc.stderr
    assert not out.exists()


@pytest.mark.parametrize(("stop", "fails"), [("1", True), ("0", False)])
def test_the_harness_passes_the_switch_to_the_converter(
    tmp_path: Path, stop: str, fails: bool
) -> None:
    """Every tier converts through lib.sh's `convert_delta`, which reads the switch the
    server sets (SCIP_STOP_ON_FAILED_DOCUMENT)."""
    index, out = _bad_utf8_index(tmp_path), tmp_path / "delta.json"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHON": sys.executable,
        "DELTA_OUT": str(out),
        "SCIP_STOP_ON_FAILED_DOCUMENT": stop,
    }
    script = (
        f'source "{_LIB}"; convert_delta --index "{index}" --commit {"h" * 40} '
        '--source-root "" --full'
    )
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, check=False
    )
    assert (proc.returncode != 0) is fails, proc.stderr
    assert out.exists() is not fails


def _converter():
    spec = importlib.util.spec_from_file_location("scip_to_delta_skip", _CONVERTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_server_logs_the_converters_warning_line() -> None:
    from server.code.app.index.compiler_tier import SKIPPED_WARNING

    assert _converter().SKIPPED_WARNING == SKIPPED_WARNING


def test_a_full_run_names_a_document_whose_path_is_not_utf8_by_its_replace_key(
    tmp_path: Path,
) -> None:
    """A path that is not UTF-8 still has a key: `replace` decoding, the one the store
    holds. A failed document is listed under it, so the server marks that one file; ""
    would have collapsed every such path onto one shared key, unnameable even to the
    skip list."""
    index = _bad_utf8_index(tmp_path)
    raw = index.read_bytes()
    assert raw.count(b"src/bad.cpp") == 1
    index.write_bytes(raw.replace(b"src/bad.cpp", b"src/\xffad.cpp"))
    out = tmp_path / "delta.json"
    proc = _run(index, out)
    assert proc.returncode == 0, proc.stderr
    delta = json.loads(out.read_text())
    assert [f["path"] for f in delta["files"]] == ["src/a.cpp"]
    assert delta["skipped_files"] == ["src/\ufffdad.cpp"]
    assert delta["stats"]["skipped_failed"] == 1
    assert "warning: skipped document 'src/\ufffdad.cpp'" in proc.stderr, proc.stderr
    window = _converter().convert(str(index), {"src/a.cpp"}, [], "h" * 40, "b" * 40, source_root="")
    assert [f["path"] for f in window["files"]] == ["src/a.cpp"]
    assert window["skipped_files"] == [] and window["stats"]["skipped_failed"] == 1


def test_a_full_run_fails_on_a_failed_document_with_no_path_at_all(tmp_path: Path) -> None:
    """The server reads a file a full run's delta does not name as gone. A document that
    fails and carries no path cannot be named, so the run fails rather than retire rows
    it cannot name."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, "src/a.cpp", [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "", [(_fn(_MARK.decode(), "bb"), 0)], [])
    raw = index.SerializeToString()
    assert raw.count(_MARK) == 1
    path = tmp_path / "nopath.scip"
    path.write_bytes(raw.replace(_MARK, b"\xff\xfe" + _MARK[2:]))
    out = tmp_path / "delta.json"
    proc = _run(path, out)
    assert proc.returncode != 0
    assert "document 1 failed and its path cannot be read" in proc.stderr, proc.stderr
    assert not out.exists()


def test_a_document_that_fails_to_convert_is_skipped_and_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conv = _converter()
    real = conv._convert_document

    def convert_document(doc, run):
        if doc.relative_path == "src/bad.cpp":
            raise KeyError("boom")
        return real(doc, run)

    monkeypatch.setattr(conv, "_convert_document", convert_document)
    index = str(_index_with(tmp_path, "g"))
    delta = conv.convert(index, None, [], "h" * 40, "", source_root="", full=True)
    assert [f["path"] for f in delta["files"]] == ["src/a.cpp"]
    assert delta["skipped_files"] == ["src/bad.cpp"]
    assert delta["stats"]["skipped_failed"] == 1
    assert "warning: skipped document 'src/bad.cpp': KeyError('boom')" in capsys.readouterr().err
    # a Go module's paths are prefixed with its directory, the skipped one too
    moduled = conv.convert(index, None, [], "h" * 40, "", source_root="", path_prefix="mod")
    assert moduled["skipped_files"] == ["mod/src/bad.cpp"]
    # each run keeps its own record: a second stream leaves the first one's as it was
    first = conv.DeltaStream(index, None, [], "h" * 40, "", source_root="", full=True)
    list(first.files)
    conv.DeltaStream(index, None, [], "h" * 40, "", source_root="", full=True)
    assert first.tail()["skipped_files"] == ["src/bad.cpp"]
    assert first.tail()["stats"]["skipped_failed"] == 1


def test_a_window_lists_only_its_own_failed_documents(tmp_path: Path) -> None:
    """The index-wide passes meet a bad document the window does not hold: it is warned
    about and counted, but not listed, so the server marks only what the window asked."""
    conv = _converter()
    index = str(_bad_utf8_index(tmp_path))
    delta = conv.convert(index, {"src/a.cpp"}, [], "h" * 40, "b" * 40, source_root="")
    assert [f["path"] for f in delta["files"]] == ["src/a.cpp"]
    assert delta["skipped_files"] == [] and delta["stats"]["skipped_failed"] == 1
    assert delta["delta_version"] == 1


def test_a_full_run_that_skipped_a_document_does_not_claim_constructor_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ctor_calls` says every factory constructor call of the namespace is in the delta.
    Here the only factory caller is the document that fails: with no edge from it and the
    claim set, `code.callers` would read the empty answer as exact."""
    index = _factory_index(tmp_path, "cxx")
    pb_index = _pb().Index()
    pb_index.ParseFromString(index.read_bytes())
    _add_doc(pb_index, "src/ok.cpp", [(_fn("f", "aa"), 0)], [])
    index.write_bytes(pb_index.SerializeToString())
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.cpp").write_text(_FACTORY_SRC)
    conv = _converter()
    real = conv._convert_document

    def convert_document(doc, run):
        if doc.relative_path == "src/a.cpp":
            raise KeyError("boom")
        return real(doc, run)

    monkeypatch.setattr(conv, "_convert_document", convert_document)
    delta = conv.convert(str(index), None, [], "h" * 40, "", source_root=str(root), full=True)
    assert delta["skipped_files"] == ["src/a.cpp"]
    assert delta["stats"]["factory_ctor_edges"] == 0
    assert "features" not in delta


def _occurrences(index, path: str, occs: list[tuple[str, list[int], int]]) -> None:
    doc = index.documents.add()
    doc.relative_path = path
    for symbol, rng, role in occs:
        occ = doc.occurrences.add()
        occ.symbol, occ.symbol_roles = symbol, role
        occ.range.extend(rng)


def _overload_index(tmp_path: Path, *, bad: bool) -> tuple[Path, Path]:
    """(index, checkout): src/a.cpp constructs Foo through `make_shared<Foo>` as in
    `_factory_index`, src/ok.cpp defines a function, and Foo's only constructor is
    declared in src/foo.h, a document that fails to decode when `bad`."""
    pb = _pb()
    head, defn = "cxx . . $", pb.SymbolRole.Definition
    col = _FACTORY_SRC.splitlines()[1].index("Foo")
    index = pb.Index()
    _occurrences(
        index,
        "src/a.cpp",
        [
            (f"{head} DB/use(aa).", [0, 5, 8], defn),
            (f"{head} std/make_shared(bb).", [1, 16, 27], 0),
            (f"{head} DB/Foo#", [1, col, col + 3], 0),
        ],
    )
    _occurrences(index, "src/ok.cpp", [(f"{head} DB/ok(ee).", [0, 5, 7], defn)])
    _occurrences(
        index,
        "src/foo.h",
        [
            (f"{head} DB/Foo#", [0, 7, 10], defn),
            # a constructor declared in the class body is a reference-role occurrence
            (f"{head} DB/Foo#Foo(cc).", [1, 2, 5], 0),
            (f"{head} DB/{_MARK.decode()}(dd).", [2, 5, 8], defn),
        ],
    )
    raw = index.SerializeToString()
    assert raw.count(_MARK) == 1
    if bad:
        raw = raw.replace(_MARK, b"\xff\xfe" + _MARK[2:])
    out = tmp_path / ("bad.scip" if bad else "good.scip")
    out.write_bytes(raw)
    root = tmp_path / "checkout"
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src" / "a.cpp").write_text(_FACTORY_SRC)
    return out, root


def test_a_factory_caller_keeps_its_rows_when_the_overload_scan_misses_a_document(
    tmp_path: Path,
) -> None:
    """Foo's only constructor is in src/foo.h, outside the window, and that document fails
    to decode. Converted without it, src/a.cpp would lose its constructor edge and the
    apply would retire the old one with neither file marked. The caller is listed in
    `skipped_files` instead: the server keeps its rows and marks it stale. A window file
    with no factory call converts as before, and so does the caller when the scan reads
    every document."""
    conv = _converter()
    window = {"src/a.cpp", "src/ok.cpp"}
    index, root = _overload_index(tmp_path, bad=False)
    whole = conv.convert(str(index), window, [], "h" * 40, "b" * 40, source_root=str(root))
    caller = next(f for f in whole["files"] if f["path"] == "src/a.cpp")
    assert "DB::Foo::Foo" in [e["to_qualified_name"] for e in caller["edges"]]
    assert whole["skipped_files"] == []

    index, root = _overload_index(tmp_path, bad=True)
    delta = conv.convert(str(index), window, [], "h" * 40, "b" * 40, source_root=str(root))
    assert [f["path"] for f in delta["files"]] == ["src/ok.cpp"]
    assert delta["skipped_files"] == ["src/a.cpp"]
    assert delta["stats"]["skipped_failed"] == 2
    assert delta["delta_version"] == 2
    # a full run lists the caller beside the document that failed
    full = conv.convert(str(index), None, [], "h" * 40, "", source_root=str(root), full=True)
    assert full["skipped_files"] == ["src/a.cpp", "src/foo.h"]
    assert "features" not in full


def test_a_full_run_whose_constructor_scan_skipped_a_document_outside_its_files_makes_no_claim(
    tmp_path: Path,
) -> None:
    """The C++ `--full` harness passes `--changed-files`, so a document the constructor
    scan could not read can sit outside the files the delta lists. src/foo.h fails to
    decode and the run converts only src/ok.cpp: nothing is listed as skipped, yet the
    scan behind the claim missed a document, so the run does not claim `ctor_calls`."""
    conv = _converter()
    index, root = _overload_index(tmp_path, bad=True)
    delta = conv.convert(
        str(index), {"src/ok.cpp"}, [], "h" * 40, "", source_root=str(root), full=True
    )
    assert [f["path"] for f in delta["files"]] == ["src/ok.cpp"]
    assert delta["skipped_files"] == [] and delta["stats"]["skipped_failed"] == 1
    assert "features" not in delta
    # the same window over an index the scan reads whole claims it
    index, root = _overload_index(tmp_path, bad=False)
    whole = conv.convert(
        str(index), {"src/ok.cpp"}, [], "h" * 40, "", source_root=str(root), full=True
    )
    assert whole["features"] == ["ctor_calls"]


def _hierarchy_index(tmp_path: Path, bad: str) -> tuple[Path, Path]:
    """(index, checkout): TypeScript classes where C extends B, and B and D extend A. As
    scip-typescript writes it, C's symbol relates to every ancestor, B and A. The document
    of the class named `bad` holds a symbol that fails to decode; "" for none."""
    pb = _pb()
    index = pb.Index()
    for name, bases in (("A", ""), ("B", "A"), ("C", "BA"), ("D", "A")):
        doc = index.documents.add()
        doc.relative_path, doc.language = f"src/{name.lower()}.ts", "typescript"
        sym = f"scip-typescript npm pkg 1.0.0 src/`{name.lower()}.ts`/{name}#"
        occ = doc.occurrences.add()
        occ.symbol, occ.symbol_roles = sym, pb.SymbolRole.Definition
        occ.range.extend([0, 13, 14])
        info = doc.symbols.add()
        info.symbol = sym
        for base in bases:
            rel = info.relationships.add()
            rel.symbol = f"scip-typescript npm pkg 1.0.0 src/`{base.lower()}.ts`/{base}#"
            rel.is_implementation = True
        if name == bad:
            doc.symbols.add().symbol = f"{sym}{_MARK.decode()}#"
    raw = index.SerializeToString()
    assert raw.count(_MARK) == (1 if bad else 0)
    out = tmp_path / f"index{bad}.scip"
    out.write_bytes(raw.replace(_MARK, b"\xff\xfe" + _MARK[2:]))
    root = tmp_path / "checkout"
    root.mkdir(exist_ok=True)
    (root / "package.json").write_text('{"name": "pkg", "version": "1.0.0"}')
    return out, root


def _inherits(delta: dict) -> dict[str, list[str]]:
    return {
        f["path"]: sorted(
            e["to_qualified_name"] for e in f["edges"] if e["edge_kind"] == "inherits"
        )
        for f in delta["files"]
    }


def test_a_subclass_keeps_its_rows_when_the_ancestor_scan_misses_a_document(
    tmp_path: Path,
) -> None:
    """C's symbol lists B and A, and only B's own relations show that A is reached through
    B. B's document fails to decode, so converted without them C would publish an
    `inherits` edge to A that its source does not declare, with C's file unmarked. C is
    listed in `skipped_files` instead, in a full run and in a window that holds only C. D
    names one base, which needs no ancestor to tell, and converts as before. When D's
    document is the one that fails, B's relations still narrow C's bases to B, and C
    converts."""
    conv = _converter()
    index, root = _hierarchy_index(tmp_path, "")
    whole = conv.convert(str(index), None, [], "h" * 40, "", source_root=str(root), full=True)
    assert _inherits(whole) == {
        "src/a.ts": [],
        "src/b.ts": ["src.a::A"],
        "src/c.ts": ["src.b::B"],
        "src/d.ts": ["src.a::A"],
    }
    assert whole["skipped_files"] == []

    index, root = _hierarchy_index(tmp_path, "B")
    full = conv.convert(str(index), None, [], "h" * 40, "", source_root=str(root), full=True)
    assert _inherits(full) == {"src/a.ts": [], "src/d.ts": ["src.a::A"]}
    assert full["skipped_files"] == ["src/b.ts", "src/c.ts"]
    assert full["stats"]["skipped_failed"] == 2
    assert full["delta_version"] == 2
    window = conv.convert(str(index), {"src/c.ts"}, [], "h" * 40, "b" * 40, source_root=str(root))
    assert window["files"] == []
    assert window["skipped_files"] == ["src/c.ts"]
    assert window["delta_version"] == 2

    index, root = _hierarchy_index(tmp_path, "D")
    full = conv.convert(str(index), None, [], "h" * 40, "", source_root=str(root), full=True)
    assert _inherits(full) == {"src/a.ts": [], "src/b.ts": ["src.a::A"], "src/c.ts": ["src.b::B"]}
    assert full["skipped_files"] == ["src/d.ts"]


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append((n & 0x7F) | (0x80 if n >> 7 else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _index_with_a_truncated_document(tmp_path: Path) -> Path:
    """`ok.py` converts; `bad.py` names itself and then carries an occurrence that declares
    more bytes than the document holds. The index's own framing is intact — the damage is
    inside one document — so the window's path read meets it before either selection or the
    per-document handler does."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, "ok.py", [(_fn("f", "aa"), 0)], [])
    bad = b"\x0a" + _varint(len("bad.py")) + b"bad.py" + b"\x22" + _varint(64) + b"\x0a\x01x"
    out = tmp_path / "index.scip"
    out.write_bytes(index.SerializeToString() + b"\x12" + _varint(len(bad)) + bad)
    return out


def test_a_malformed_document_outside_the_window_does_not_fail_the_run(tmp_path: Path) -> None:
    """The window names only `ok.py`. Reading the documents' paths to select the window
    meets `bad.py`'s truncation first, and a document the run was never going to convert
    must not fail it: the path read reports what it read and the window converts."""
    conv = _converter()
    delta = conv.convert(
        str(_index_with_a_truncated_document(tmp_path)), {"ok.py"}, [], "h" * 40, ""
    )
    assert [f["path"] for f in delta["files"]] == ["ok.py"]
    assert delta["skipped_files"] == []


def test_a_malformed_document_in_a_full_run_is_skipped_under_its_path(tmp_path: Path) -> None:
    """With no window the document is converted, refused, and named under the path read
    before the damage — the skip handler asks for that path, so it must not raise."""
    conv = _converter()
    delta = conv.convert(
        str(_index_with_a_truncated_document(tmp_path)), None, [], "h" * 40, "", full=True
    )
    assert [f["path"] for f in delta["files"]] == ["ok.py"]
    assert delta["skipped_files"] == ["bad.py"]
    assert delta["stats"]["skipped_failed"] == 1


def test_a_document_whose_own_name_cannot_be_read_fails_the_run(tmp_path: Path) -> None:
    """`bad.py`'s path field is truncated, so nothing names the document and a window
    cannot say whether it was selected. Converting without it could leave rows the run was
    asked to refresh unmarked, and it cannot be listed as skipped: the run fails."""

    def index_bytes() -> bytes:
        pb = _pb()
        index = pb.Index()
        index.metadata.project_root = "file:///nonexistent-checkout"
        _add_doc(index, "ok.py", [(_fn("f", "aa"), 0)], [])
        nameless = b"\x0a" + _varint(64) + b"bad.py"
        return index.SerializeToString() + b"\x12" + _varint(len(nameless)) + nameless

    index = tmp_path / "index.scip"
    index.write_bytes(index_bytes())
    conv = _converter()
    with pytest.raises(ValueError, match="path cannot be read"):
        conv.convert(str(index), {"ok.py"}, [], "h" * 40, "")
