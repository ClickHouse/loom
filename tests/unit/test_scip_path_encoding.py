"""A path whose bytes are not UTF-8 survives the window: `git_paths` lists every path
git reported, NUL-separated and undropped, the readers decode each one as UTF-8 with
`replace` — the key the store holds — and a file whose path bytes change between two
commits is retired under the old key. A real git repository; no ClickHouse.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.unit.test_scip_to_delta_cli import _CONVERTER, _add_doc, _fn, _pb

_HARNESS = _CONVERTER.parent
_LIB = _HARNESS / "lib.sh"
_TS_PROJECTS = _HARNESS / "scip_ts_projects.py"
_MERGE = _HARNESS / "scip_merge_indexes.py"

_VALID = "src/café.ts"  # UTF-8: 63 61 66 c3 a9 2e 74 73
_VALID_BYTES = b"src/caf\xc3\xa9.ts"
_INVALID = b"src/caf\xe9.ts"  # c3 a9 replaced by the single byte e9: not UTF-8
_KEY = "src/caf\ufffd.ts"  # what `replace` decoding makes of _INVALID

# A project directory whose own name is not UTF-8: the harness names it as argv text
# (a lone surrogate, from the surrogate escape Python decodes those bytes with), a
# document path inside it as `replace`-decoded text. One key, `caf\ufffd`.
_BAD_DIR = b"caf\xe9"
_BAD_DIR_KEY = "caf\ufffd"
_BAD_DIR_ARG = _BAD_DIR.decode("utf-8", "surrogateescape")
# A second member directory that is also not UTF-8 and decodes with `replace` to the
# same text as _BAD_DIR: the two are one ownership key under `replace`, two under
# `surrogateescape`.
_BAD_DIR_SIBLING = b"caf\xe8"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _put(repo: Path, path: bytes, blob: bytes) -> None:
    """`path` holds `blob` in the index, with no file of that name on disk: macOS cannot
    create a name that is not UTF-8 (EIO), and git reads the entry either way."""
    done = subprocess.run(
        [
            "git",
            "-C",
            os.fsencode(repo),
            b"update-index",
            b"--add",
            b"--cacheinfo",
            b"100644," + blob + b"," + path,
        ],
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr


def _repo_at(tmp_path: Path, name: bytes) -> tuple[Path, str]:
    """A repository whose one commit holds a file at `name` (raw bytes), built in the
    index: no name in these tests ever reaches the filesystem."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    blob = subprocess.run(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=b"export const a = 1;\n",
        capture_output=True,
        check=True,
    ).stdout.strip()
    _put(repo, name, blob)
    return repo, _commit(repo, "init")


def _move(repo: Path, old: bytes, new: bytes) -> None:
    """The same blob moves to `new` in the index; the two commits differ by that path."""
    blob = subprocess.run(
        ["git", "-C", os.fsencode(repo), b"rev-parse", b"HEAD:" + old],
        capture_output=True,
        check=True,
    ).stdout.strip()
    done = subprocess.run(
        ["git", "-C", os.fsencode(repo), b"update-index", b"--force-remove", b"--", old],
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr
    _put(repo, new, blob)


def _split(path: Path) -> list[bytes]:
    return [name for name in path.read_bytes().split(b"\0") if name]


def _window(repo: Path, base: str, head: str, out: Path) -> tuple[list[bytes], list[bytes]]:
    """`window_files` over a real repository: the two lists as raw names."""
    out.mkdir(parents=True)
    script = (
        "set -euo pipefail\n"
        f'cd "{repo}"\n'
        f'source "{_LIB}"\n'
        f'window_files "{out}" "{base}" "{head}" "*.ts"\n'
    )
    env = {**os.environ, "PYTHON": sys.executable}
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    return _split(out / "changed.txt"), _split(out / "deleted.txt")


def _gits_own(repo: Path, base: str, head: str, diff_filter: str) -> list[bytes]:
    """git's own list for the same window, NUL-separated: what nothing may be missing from."""
    raw = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            f"--diff-filter={diff_filter}",
            "--end-of-options",
            base,
            head,
            "--",
        ],
        check=True,
        capture_output=True,
    ).stdout
    return [name for name in raw.split(b"\0") if name]


def _converter():
    spec = importlib.util.spec_from_file_location("scip_to_delta_encoding", _CONVERTER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _ts_projects():
    spec = importlib.util.spec_from_file_location("scip_ts_projects_encoding", _TS_PROJECTS)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _merge():
    spec = importlib.util.spec_from_file_location("scip_merge_indexes_encoding", _MERGE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _index(tmp_path: Path) -> Path:
    """An index holding src/café.ts and a document whose path is the raw _INVALID bytes
    (`src/cafX.ts` is the same length as _INVALID, so every length prefix still holds
    and python-protobuf refuses the path)."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    _add_doc(index, _VALID, [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "src/cafX.ts", [(_fn("g", "bb"), 0)], [])
    raw = index.SerializeToString()
    assert raw.count(b"src/cafX.ts") == 1
    path = tmp_path / "index.scip"
    path.write_bytes(raw.replace(b"src/cafX.ts", _INVALID))
    return path


def test_a_path_that_stops_being_utf8_is_retired_under_its_old_key(tmp_path: Path) -> None:
    """The window lists the new raw path and the old one, nothing dropped; the old path
    is the delta's `deleted_files` (the server retires those rows), and the new one is
    keyed by the `replace` decoding, the same key the store holds for it."""
    repo, base = _repo_at(tmp_path, _VALID_BYTES)
    _move(repo, _VALID_BYTES, _INVALID)
    head = _commit(repo, "rename the file to a name whose bytes are not UTF-8")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert changed == _gits_own(repo, base, head, "d") == [_INVALID]
    assert deleted == _gits_own(repo, base, head, "D") == [_VALID_BYTES]
    assert [name.decode("utf-8", "replace") for name in deleted] == [_VALID]
    assert [name.decode("utf-8", "replace") for name in changed] == [_KEY]

    conv = _converter()
    assert conv._path_list(str(tmp_path / "work" / "deleted.txt")) == [_VALID]
    assert conv._path_list(str(tmp_path / "work" / "changed.txt")) == [_KEY]
    assert _ts_projects()._read_lines(tmp_path / "work" / "changed.txt") == [_KEY]

    delta = conv.convert(str(_index(tmp_path)), {_KEY}, [_VALID], "h" * 40, base, source_root="")
    assert delta["deleted_files"] == [_VALID]
    assert delta["files"] == [] and delta["skipped_files"] == [_KEY]
    assert delta["stats"]["skipped_failed"] == 1


def test_the_reverse_change_retires_the_replace_key(tmp_path: Path) -> None:
    """A path that becomes UTF-8 again: the deleted entry is the `replace` key the old
    document was indexed under, so the rows it names are the rows that exist."""
    repo, base = _repo_at(tmp_path, _INVALID)
    _move(repo, _INVALID, _VALID_BYTES)
    head = _commit(repo, "rename the file to a UTF-8 name")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert changed == [_VALID_BYTES]
    assert deleted == [_INVALID] == _gits_own(repo, base, head, "D")
    conv = _converter()
    assert conv._path_list(str(tmp_path / "work" / "deleted.txt")) == [_KEY]
    delta = conv.convert(str(_index(tmp_path)), {_VALID}, [_KEY], "h" * 40, base, source_root="")
    assert delta["deleted_files"] == [_KEY]
    assert [f["path"] for f in delta["files"]] == [_VALID]


def test_two_undecodable_paths_keep_distinct_keys(tmp_path: Path) -> None:
    """The key orders and pairs documents: `replace` keeps `src/…` and `lib/…` apart,
    where "" put every undecodable path on one shared key."""
    pb = _pb()
    conv = _converter()
    keys = []
    for directory in (b"src/", b"lib/"):
        mark = directory + b"paX.ts"
        doc = pb.Document()
        doc.relative_path = mark.decode()
        payload = doc.SerializeToString().replace(mark, directory + b"pa\xff.ts")
        keys.append(conv._document_path(payload))
    assert keys == ["src/pa\ufffd.ts", "lib/pa\ufffd.ts"]
    assert keys[0] != keys[1]


def test_a_deleted_path_holding_a_newline_is_still_listed(tmp_path: Path) -> None:
    """git C-quotes a name holding a newline; a list that drops the quoted line loses
    the deletion, and the server keeps the rows of a file that vanished. The NUL list
    carries the name whole, and it decodes to the key the store holds."""
    repo, base = _repo_at(tmp_path, _VALID_BYTES)
    _move(repo, _VALID_BYTES, b"src/we\nird.ts")
    head = _commit(repo, "rename the file to a name holding a newline")

    changed, deleted = _window(repo, base, head, tmp_path / "work")
    assert changed == [b"src/we\nird.ts"]
    assert deleted == [_VALID_BYTES]
    delta = _converter().convert(
        str(_index(tmp_path)), {"src/we\nird.ts"}, [_VALID], "h" * 40, base, source_root=""
    )
    assert delta["deleted_files"] == [_VALID]


def _module_index(tmp_path: Path, names: list[str]) -> Path:
    """An index of a module below the repository root: its document paths are
    module-relative, and `--path-prefix` puts the module's directory back."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///nonexistent-checkout"
    for i, name in enumerate(names):
        _add_doc(index, name, [(_fn(f"f{i}", "aa"), 0)], [])
    path = tmp_path / "module.scip"
    path.write_bytes(index.SerializeToString())
    return path


def _convert_bytes(tmp_path: Path, index: Path, *extra: bytes) -> dict:
    """`scip_to_delta.py` over a window whose names are raw bytes: the module's
    directory arrives as argv (which Python decodes with `surrogateescape`), the lists
    as the NUL file git wrote."""
    out = tmp_path / "delta.json"
    proc = subprocess.run(
        [
            os.fsencode(sys.executable),
            os.fsencode(_CONVERTER),
            b"--index",
            os.fsencode(index),
            b"--commit",
            b"h" * 40,
            b"--source-root",
            b"",
            *extra,
            b"--dry-run",
            os.fsencode(out),
        ],
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(out.read_text())


def test_a_deleted_file_under_an_undecodable_project_keeps_the_projects_key(
    tmp_path: Path,
) -> None:
    """The module's directory reaches the script as argv text holding a lone surrogate,
    the window's names as `replace`-decoded text. Both are the same repository path only
    after one decode: otherwise a deleted file under it carries the prefix twice and
    names no row, and the module's own document is not the changed one."""
    changed = tmp_path / "changed.bin"
    changed.write_bytes(_BAD_DIR + b"/a.ts\0")
    deleted = tmp_path / "deleted.bin"
    deleted.write_bytes(_BAD_DIR + b"/gone.ts\0")

    delta = _convert_bytes(
        tmp_path,
        _module_index(tmp_path, ["a.ts", "gone.ts"]),
        b"--path-prefix",
        _BAD_DIR,
        b"--changed-files",
        os.fsencode(changed),
        b"--deleted-files",
        os.fsencode(deleted),
    )
    assert [f["path"] for f in delta["files"]] == [_BAD_DIR_KEY + "/a.ts"]
    assert delta["deleted_files"] == [_BAD_DIR_KEY + "/gone.ts"]


def test_merge_keeps_a_document_of_a_member_whose_directory_is_not_utf8(
    tmp_path: Path,
) -> None:
    """The plan names the member as argv text (a surrogate escape), the merged document's
    path as `replace`-decoded text; ownership compares the two. A member whose own name
    is not UTF-8 owns its documents only after one decode — without it the merge is
    empty and the converter cannot mark the member's document stale."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///repo"
    _add_doc(index, "cafX/a.ts", [(_fn("f", "aa"), 0)], [])
    part = tmp_path / "app.scip"
    # `cafX` is the same length as _BAD_DIR, so every length prefix still holds
    part.write_bytes(index.SerializeToString().replace(b"cafX/", _BAD_DIR + b"/"))

    out = tmp_path / "merged.scip"
    _merge().merge_indexes([part], out, projects=[_BAD_DIR_ARG])
    assert _BAD_DIR + b"/a.ts" in out.read_bytes()


def test_a_member_keeps_only_the_documents_of_its_own_raw_name(tmp_path: Path) -> None:
    """Two member directories whose names are not UTF-8, differing in the one byte that
    `replace` folds to the same U+FFFD: the merge compares raw paths, so a member selected
    alone does not take the other's document — which would advance this member's index
    while the other's rows stayed, or drop its own and leave the index empty."""
    pb = _pb()
    index = pb.Index()
    index.metadata.project_root = "file:///repo"
    _add_doc(index, "cafX/a.ts", [(_fn("f", "aa"), 0)], [])
    _add_doc(index, "cafY/b.ts", [(_fn("g", "bb"), 0)], [])
    part = tmp_path / "app.scip"
    # `cafX` and `cafY` are each the same length as _BAD_DIR, so every length prefix holds
    part.write_bytes(
        index.SerializeToString()
        .replace(b"cafX/", _BAD_DIR + b"/")
        .replace(b"cafY/", _BAD_DIR_SIBLING + b"/")
    )

    out = tmp_path / "merged.scip"
    kept = _merge().merge_indexes([part], out, projects=[_BAD_DIR_ARG])

    assert _BAD_DIR + b"/a.ts" in out.read_bytes()
    assert _BAD_DIR_SIBLING not in out.read_bytes()
    assert kept == {_BAD_DIR_KEY + "/a.ts"}
