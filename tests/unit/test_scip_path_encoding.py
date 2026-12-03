"""A path whose bytes are not UTF-8 survives the window: `git_paths` lists every path
git reported, NUL-separated and undropped, the readers decode each one as UTF-8 with
`replace` — the key the store holds — and a file whose path bytes change between two
commits is retired under the old key. A real git repository; no ClickHouse.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from tests.unit.test_scip_to_delta_cli import _CONVERTER, _add_doc, _fn, _pb

_HARNESS = _CONVERTER.parent
_LIB = _HARNESS / "lib.sh"
_TS_PROJECTS = _HARNESS / "scip_ts_projects.py"

_VALID = "src/café.ts"  # UTF-8: 63 61 66 c3 a9 2e 74 73
_VALID_BYTES = b"src/caf\xc3\xa9.ts"
_INVALID = b"src/caf\xe9.ts"  # c3 a9 replaced by the single byte e9: not UTF-8
_KEY = "src/caf\ufffd.ts"  # what `replace` decoding makes of _INVALID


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
