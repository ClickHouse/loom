"""`loom.scip` and `loom scip-upload` (the Python SDK's command): an index converted with
the harness's converter, its delta cut into parts that each fit the byte cap, the parts
sent under one batch id through `code.scip_ingest`, and the apply's outcome read from
`code.scip_status`.

The server is an `httpx.MockTransport` that keeps each part and answers each status
question from a list."""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from loom import cli
from loom.agent import Agent
from loom.scip import MAX_PART_BYTES, PRODUCERS, split_parts, upload_delta, write_delta_file

from server.cli.login import SDK_COMMANDS
from tests.unit.test_cli_curator import _wired
from tests.unit.test_scip_to_delta_cli import _index, _lines, _pb

SHA = "a" * 40


class _Server:
    """Keeps each `code.scip_ingest` body and answers `code.scip_status` with the next
    of `statuses` (the last one again once they run out)."""

    def __init__(self, *statuses: dict[str, Any], refuse: int = 0, refuse_status: int = 0) -> None:
        self.statuses, self.refuse, self.refuse_status = list(statuses), refuse, refuse_status
        self.parts: list[dict[str, Any]] = []
        self.asked: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v1/code.scip_ingest":
            if self.refuse:
                return httpx.Response(self.refuse, json={"code": "validation", "message": "no"})
            self.parts.append(body)
            return httpx.Response(
                200,
                json={
                    "batch_id": body["batch_id"],
                    "parts_received": len(self.parts),
                    "total_parts": body["total_parts"],
                    "complete": len(self.parts) == body["total_parts"],
                },
            )
        assert request.url.path == "/v1/code.scip_status"
        self.asked.append(body)
        if self.refuse_status:
            return httpx.Response(self.refuse_status, json={"code": "validation", "message": "no"})
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(200, json={"batch_id": body["batch_id"], **status})

    def payload(self) -> str:
        return "".join(p["payload"] for p in sorted(self.parts, key=lambda p: p["seq"]))


APPLIED = {"status": "applied", "parts_received": 1, "total_parts": 1}
PENDING = {"status": "pending", "parts_received": 1, "total_parts": 1}
FAILED = {"status": "failed", "parts_received": 1, "total_parts": 1, "error": "bad delta"}


def test_parts_fit_the_cap_and_never_split_a_character() -> None:
    data = ("ab€" * 50).encode()  # € is three bytes
    for cap in (4, 5, 7, 64):
        parts = split_parts(data, cap)
        assert all(len(p.encode()) <= cap for p in parts)
        assert "".join(parts).encode() == data
    assert split_parts(b"", 64) == [""]
    with pytest.raises(ValueError, match="at least 4"):
        split_parts(data, 3)


def test_the_delta_file_is_the_converters(tmp_path: Path) -> None:
    out = tmp_path / "delta.json"
    counts = write_delta_file(_index(tmp_path), out, commit=SHA, producer="scip-clang")
    delta = json.loads(out.read_text())
    assert delta["commit"] == SHA
    assert [f["path"] for f in delta["files"]] == ["src/a.cpp", "src/b.cpp"]
    assert (counts["files"], counts["symbols"]) == (2, 3)
    # a window converts its own files and lists the ones it deleted
    write_delta_file(
        _index(tmp_path),
        out,
        commit=SHA,
        producer="scip-clang",
        changed_files=["src/b.cpp"],
        deleted_files=["src/gone.cpp"],
        source_root="",
    )
    delta = json.loads(out.read_text())
    assert [f["path"] for f in delta["files"]] == ["src/b.cpp"]
    assert delta["deleted_files"] == ["src/gone.cpp"]


async def _upload(server: _Server, delta: Path, **kw: Any) -> Any:
    agent = Agent("acme", "", "loom-cli", base_url="http://example.invalid")
    try:
        return await upload_delta(
            agent, delta, namespace="api", producer="scip-clang", commit=SHA, **{"poll_s": 0, **kw}
        )
    finally:
        await agent.close()


def test_the_parts_go_under_one_batch_and_the_apply_is_awaited(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(PENDING, APPLIED))
    delta = tmp_path / "delta.json"
    write_delta_file(_index(tmp_path), delta, commit=SHA, producer="scip-clang")
    done = asyncio.run(_upload(server, delta, part_bytes=100, base="b" * 40))
    assert done.status == "applied" and done.parts == len(server.parts) > 1
    assert {p["batch_id"] for p in server.parts} == {done.batch_id}
    assert [p["seq"] for p in server.parts] == list(range(done.parts))
    assert {(p["total_parts"], p["namespace"], p["producer"]) for p in server.parts} == {
        (done.parts, "api", "scip-clang")
    }
    assert {(p["commit_sha"], p["base_sha"]) for p in server.parts} == {(SHA, "b" * 40)}
    assert all(len(p["payload"].encode()) <= 100 for p in server.parts)
    assert server.payload() == delta.read_text()
    assert [a["batch_id"] for a in server.asked] == [done.batch_id] * 2


@pytest.mark.parametrize(("named", "sent"), [("", "acme"), ("other", "other")])
def test_the_agents_org_is_sent_unless_the_caller_names_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, named: str, sent: str
) -> None:
    delta = tmp_path / "delta.json"
    delta.write_text("{}")
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    asyncio.run(_upload(server, delta, org=named))
    assert {p["org"] for p in server.parts} == {a["org"] for a in server.asked} == {sent}


def test_a_failed_apply_and_one_not_waited_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    delta = tmp_path / "delta.json"
    delta.write_text("{}")
    server = _wired(monkeypatch, tmp_path, _Server(FAILED))
    done = asyncio.run(_upload(server, delta))
    assert (done.status, done.error, done.parts) == ("failed", "bad delta", 1)
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    done = asyncio.run(_upload(server, delta, wait_s=0))
    assert (done.status, server.asked) == ("pending", [])


class _SlowServer:
    """`_Server`, answering `code.scip_status` only after `delay` seconds and noting when
    each status request started (time.monotonic)."""

    def __init__(self, delay: float, *statuses: dict[str, Any]) -> None:
        self.server, self.delay = _Server(*statuses), delay
        self.started: list[float] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/code.scip_status":
            self.started.append(time.monotonic())
            await asyncio.sleep(self.delay)
        return self.server(request)


@pytest.mark.parametrize(
    ("delay", "wait_s", "status"), [(0.5, 0.05, "pending"), (0.0, 10.0, "applied")]
)
def test_the_wait_bounds_the_whole_polling_phase(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delay: float, wait_s: float, status: str
) -> None:
    """The status is asked at once, not after the first interval: a wait shorter than the
    interval still asks once, before the deadline, and a status request still in flight
    at the deadline ends the wait as pending."""
    delta = tmp_path / "delta.json"
    delta.write_text("{}")
    server = _SlowServer(delay, APPLIED)
    _wired(monkeypatch, tmp_path, cast(Any, server))  # MockTransport awaits an async handler
    began = time.monotonic()
    done = asyncio.run(_upload(server.server, delta, wait_s=wait_s, poll_s=10))
    assert done.status == status and time.monotonic() - began < min(wait_s, 5) + 0.3
    assert len(server.started) == 1 and server.started[0] - began < wait_s


def _cli(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(["scip-upload", *argv])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def _args(index: Path, *extra: str) -> list[str]:
    return [
        "--index",
        str(index),
        "--namespace",
        "api",
        "--producer",
        "clang",
        "--commit",
        SHA,
        "--wait",
        "1",
        *extra,
    ]


def test_the_command_converts_uploads_and_reports_the_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "scip-upload" in cli.COMMANDS and "scip-upload" in SDK_COMMANDS
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    code, out, err = _cli(capsys, *_args(_index(tmp_path), "--part-bytes", "200"))
    assert (code, err) == (0, "")
    batch = server.parts[0]["batch_id"]
    assert out.splitlines()[0].startswith("delta: 2 files, 3 symbols")
    assert out.splitlines()[1:] == [f"batch {batch}: {len(server.parts)} parts uploaded", "applied"]
    assert {p["producer"] for p in server.parts} == {PRODUCERS["clang"]} == {"scip-clang"}
    assert json.loads(server.payload())["commit"] == SHA


@pytest.mark.parametrize(
    ("statuses", "wait", "code", "said"),
    [
        ((FAILED,), "1", 1, "failed: bad delta"),
        ((PENDING,), "0.05", 1, "pending: not applied after 0.05s"),
        ((PENDING,), "0", 0, "pending: not waited for"),
    ],
)
def test_the_exit_code_follows_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    statuses: tuple[dict[str, Any], ...],
    wait: str,
    code: int,
    said: str,
) -> None:
    _wired(monkeypatch, tmp_path, _Server(*statuses))
    got, out, err = _cli(capsys, *_args(_index(tmp_path), "--wait", wait))
    assert got == code
    assert said in out + err


def test_a_refused_part_and_an_unreadable_index_exit_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED, refuse=422))
    code, _out, err = _cli(capsys, *_args(_index(tmp_path)))
    assert code == 2 and "scip-upload" in err and server.asked == []
    bad = tmp_path / "bad.scip"
    bad.write_bytes(b"\xff\xff\xff")
    code, _out, err = _cli(capsys, *_args(bad))
    assert code == 2 and "scip-upload" in err and server.parts == []
    # a metadata record that does not decode, read for the default source root
    bad.write_bytes(b"\x0a\x01\xff")
    argv = _args(bad)
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and "metadata does not decode" in err and server.parts == []


def test_every_part_carries_the_entry_lease_holder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under `loom code entry-lock` (LOOM_ENTRY_LEASE_HOLDER set), every part names the
    holder, the last one included, so the server refuses a part once the lease moved;
    without the wrapper no part names one (an unfenced upload)."""
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    monkeypatch.setenv("LOOM_ENTRY_LEASE_HOLDER", "host-1:4242:abc")
    code, _out, _err = _cli(capsys, *_args(_index(tmp_path), "--part-bytes", "200"))
    assert code == 0 and len(server.parts) > 2
    assert [p.get("entry_lease_holder") for p in server.parts] == ["host-1:4242:abc"] * len(
        server.parts
    )
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    monkeypatch.delenv("LOOM_ENTRY_LEASE_HOLDER")
    code, _out, _err = _cli(capsys, *_args(_index(tmp_path), "--part-bytes", "200"))
    assert code == 0 and not any("entry_lease_holder" in p for p in server.parts)


def test_a_refused_status_request_keeps_the_batch_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every part taken, the first status request refused (422): the command exits 2 with
    the refusal on stderr, and the batch id it can ask about later is already on stdout."""
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED, refuse_status=422))
    code, out, err = _cli(capsys, *_args(_index(tmp_path), "--part-bytes", "200"))
    batch = server.parts[0]["batch_id"]
    assert code == 2 and len(server.asked) == 1
    assert f"batch {batch}: {len(server.parts)} parts uploaded" in out.splitlines()
    assert "scip-upload" in err and "no" in err


def test_the_default_part_fits_the_servers_default_cap() -> None:
    from server.settings import Settings

    assert MAX_PART_BYTES < Settings.model_fields["code_scip_max_part_bytes"].default


def _ts_index(tmp_path: Path) -> tuple[Path, Path]:
    """The two-package TypeScript checkout and its index (its project root the checkout)."""
    from tests.unit.test_scip_ts_kind_prepass import _checkout
    from tests.unit.test_scip_ts_kind_prepass import _index as ts_index

    root = tmp_path / "ts"
    root.mkdir()
    _checkout(root)
    return root, ts_index(root, "full.scip", members="ab")


def test_a_typescript_index_without_its_checkout_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, index = _ts_index(tmp_path)
    moved = tmp_path / "moved.scip"
    index.rename(moved)
    shutil.rmtree(root)  # the build host's checkout, which the project root names
    with pytest.raises(ValueError, match="pass --source-root"):
        write_delta_file(moved, tmp_path / "d.json", commit=SHA, producer="scip-typescript")
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = [*_args(moved)]
    argv[argv.index("clang")] = "typescript"
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and "--source-root" in err and server.parts == []


def test_a_project_root_uri_is_percent_decoded(tmp_path: Path) -> None:
    """The two-package checkout under `my checkout`: the index's project root is the URI
    `file://…/my%20checkout/ts`, read as the directory it names, so the default
    conversion maps both packages as an explicit source root does."""
    base = tmp_path / "my checkout"
    base.mkdir()
    root, index = _ts_index(base)
    explicit = write_delta_file(
        index, tmp_path / "e.json", commit=SHA, producer="scip-typescript", source_root=root
    )
    got = write_delta_file(index, tmp_path / "d.json", commit=SHA, producer="scip-typescript")
    assert (got["files"], got["symbols"], got["edges"]) == (2, 3, 2)
    assert (explicit["files"], explicit["symbols"], explicit["edges"]) == (2, 3, 2)


def _syntax_first(index: Path) -> None:
    """A syntax-only occurrence (no symbol, as the schema allows) put first in the
    index's first document."""
    from loom.scip.scip_to_delta import _ensure_scip_pb2

    pb = _ensure_scip_pb2().Index()
    pb.ParseFromString(index.read_bytes())
    occurrences = list(pb.documents[0].occurrences)
    del pb.documents[0].occurrences[:]
    pb.documents[0].occurrences.add().range.extend([0, 0, 6])
    pb.documents[0].occurrences.extend(occurrences)
    index.write_bytes(pb.SerializeToString())


def test_a_syntax_only_occurrence_does_not_hide_the_scheme(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The scheme is read from the first occurrence that names a symbol: an index whose
    first occurrence names none converts as before on its checkout, and a checkout that
    declares package b twice is still refused."""
    root, index = _ts_index(tmp_path)
    plain = write_delta_file(index, tmp_path / "plain.json", commit=SHA, producer="scip-typescript")
    _syntax_first(index)
    got = write_delta_file(index, tmp_path / "syntax.json", commit=SHA, producer="scip-typescript")
    assert (got["symbols"], got["edges"]) == (plain["symbols"], plain["edges"]) == (3, 2)
    _copy_b_to_aa(root)
    out = tmp_path / "d.json"
    package = "package b is at b in the index and at aa, b in the checkout"
    with pytest.raises(ValueError, match=re.escape(package)):
        write_delta_file(index, out, commit=SHA, producer="scip-typescript")
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = [*_args(index)]
    argv[argv.index("clang")] = "typescript"
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and package in err and server.parts == []


def _copy_b_to_aa(root: Path) -> None:
    """A second directory claims package b: only b's package.json copied to aa/."""
    (root / "aa").mkdir()
    shutil.copy(root / "b" / "package.json", root / "aa" / "package.json")


def _empty_checkout(root: Path) -> None:
    """Everything but the index gone from the checkout."""
    for entry in root.iterdir():
        if entry.is_dir():
            shutil.rmtree(entry)
        elif entry.name != "full.scip":
            entry.unlink()


@pytest.mark.parametrize(
    ("change", "package"),
    [
        (_copy_b_to_aa, "package b is at b in the index and at aa, b in the checkout"),
        (lambda root: shutil.rmtree(root / "b"), "package b is at b in the index and at no "),
        (_empty_checkout, "package a is at a in the index and at no directory"),
    ],
    ids=["doubled", "missing", "empty"],
)
@pytest.mark.parametrize("window", [["a/src/index.ts"], ["b/src/index.ts"], None])
def test_a_checkout_that_does_not_map_every_package_once_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    change: Any,
    package: str,
    window: list[str] | None,
) -> None:
    """The index unchanged, the two-package checkout given a second directory for b,
    without b, or emptied: a call into b would land in another directory or read as an
    external. The whole conversion is refused, naming the package, for a's caller-only
    window, b's and a full run, and `loom scip-upload` exits 2 with nothing sent."""
    root, index = _ts_index(tmp_path)
    whole = tmp_path / "intact.json"
    write_delta_file(index, whole, commit=SHA, producer="scip-typescript", changed_files=window)
    assert json.loads(whole.read_text())["files"]
    change(root)
    out = tmp_path / "d.json"
    with pytest.raises(ValueError, match=re.escape(package)):
        write_delta_file(index, out, commit=SHA, producer="scip-typescript", changed_files=window)
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = [*_args(index)]
    argv[argv.index("clang")] = "typescript"
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and package in err and server.parts == []


@pytest.mark.parametrize("window", [["a/src/index.ts"], None])
def test_a_doubled_package_the_index_only_calls_into_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    window: list[str] | None,
) -> None:
    """An index of member `a` alone defines nothing of b and calls b's `f`; with only b's
    package.json copied to aa/, the call would land on `aa.src.index::f`. A package the
    index refers to that the checkout declares twice refuses the conversion like a
    defined one, and `loom scip-upload` exits 2 with nothing sent."""
    from tests.unit.test_scip_ts_kind_prepass import _checkout
    from tests.unit.test_scip_ts_kind_prepass import _index as ts_index

    root = tmp_path / "ts"
    root.mkdir()
    _checkout(root)
    index = ts_index(root, "window.scip", members="a")
    whole = tmp_path / "intact.json"
    write_delta_file(index, whole, commit=SHA, producer="scip-typescript", changed_files=window)
    assert json.loads(whole.read_text())["files"]
    _copy_b_to_aa(root)
    out = tmp_path / "d.json"
    package = "package b is referred to in the index and at aa, b in the checkout"
    with pytest.raises(ValueError, match=re.escape(package)):
        write_delta_file(index, out, commit=SHA, producer="scip-typescript", changed_files=window)
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = [*_args(index)]
    argv[argv.index("clang")] = "typescript"
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and package in err and server.parts == []


_REL_A_SRC = """import { Derived } from "../../c/src/index.js";
export class Child extends Derived {
  f(): void {}
}
"""
_REL_C_SRC = """import { Base } from "../../b/src/index.js";
export class Derived extends Base {}
"""
_REL_B_SRC = """export class Base {
  f(): void {}
}
"""


def _relationship_only_index(root: Path) -> Path:
    """An index of member `a` alone: `Child` extends c's `Derived`, which inherits `f`
    from b's `Base`. b appears only as a relationship target in `doc.symbols`
    (`Child` and `Child.f` are implementations of `Base` and `Base.f`), in no occurrence."""
    from tests.unit.test_scip_ts_kind_prepass import _occ, _pb

    for name, src in (("a", _REL_A_SRC), ("b", _REL_B_SRC), ("c", _REL_C_SRC)):
        (root / name / "src").mkdir(parents=True)
        (root / name / "package.json").write_text(f'{{"name": "{name}", "version": "1.0.0"}}')
        (root / name / "src" / "index.ts").write_text(src)
    (root / "package.json").write_text('{"name": "syn", "private": true}')
    a, b, c = (f"scip-typescript npm {n} 1.0.0 src/`index.ts`/" for n in "abc")
    index = _pb().Index()
    index.metadata.project_root = root.as_uri()
    doc = index.documents.add()
    doc.relative_path = "a/src/index.ts"
    _occ(doc, c + "Derived#", [0, 9, 16])  # the import
    _occ(doc, a + "Child#", [1, 13, 18], [1, 0, 3, 1])
    _occ(doc, c + "Derived#", [1, 27, 34])
    _occ(doc, a + "Child#f().", [2, 2, 3], [2, 2, 2, 14])
    for symbol, targets in (
        (a + "Child#", [c + "Derived#", b + "Base#"]),
        (a + "Child#f().", [b + "Base#f()."]),
    ):
        si = doc.symbols.add()
        si.symbol = symbol
        for target in targets:
            rel = si.relationships.add()
            rel.symbol = target
            rel.is_implementation = True
    out = root / "rel.scip"
    out.write_bytes(index.SerializeToString())
    return out


@pytest.mark.parametrize("window", [["a/src/index.ts"], None])
def test_a_doubled_package_named_only_by_a_relationship_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    window: list[str] | None,
) -> None:
    """The reviewer's repro: an index of `a` alone names b only as the target of
    `Child.f`'s `is_implementation` relationship. The intact checkout converts with the
    override on `b.src.index::Base::f`; with b's package.json copied to aa/, the
    conversion is refused, naming b, with and without the changed-files window, and
    `loom scip-upload` exits 2 with nothing sent."""
    root = tmp_path / "ts"
    root.mkdir()
    index = _relationship_only_index(root)
    whole = tmp_path / "intact.json"
    write_delta_file(index, whole, commit=SHA, producer="scip-typescript", changed_files=window)
    edges = [e for f in json.loads(whole.read_text())["files"] for e in f["edges"]]
    assert ("overrides", "b.src.index::Base::f") in {
        (e["edge_kind"], e["to_qualified_name"]) for e in edges
    }
    _copy_b_to_aa(root)
    out = tmp_path / "d.json"
    package = "package b is referred to in the index and at aa, b in the checkout"
    with pytest.raises(ValueError, match=re.escape(package)):
        write_delta_file(index, out, commit=SHA, producer="scip-typescript", changed_files=window)
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = [*_args(index)]
    argv[argv.index("clang")] = "typescript"
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and package in err and server.parts == []


def test_the_server_tier_still_converts_a_checkout_without_one_package(
    tmp_path: Path,
) -> None:
    """The server's own tier runs `scip_to_delta.py` on the tree it indexed: a package
    its map lacks converts as on main (its symbols read as externals), with no refusal
    and no skipped document."""
    import subprocess
    import sys

    from tests.unit.test_scip_ts_kind_prepass import _CONVERTER

    root, index = _ts_index(tmp_path)
    shutil.rmtree(root / "b")
    out = tmp_path / "d.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(index),
            "--commit",
            SHA,
            "--source-root",
            str(root),
            "--dry-run",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    delta = json.loads(out.read_text())
    assert [f["path"] for f in delta["files"]] == ["a/src/index.ts", "b/src/index.ts"]
    assert not delta.get("skipped_files")


@pytest.mark.parametrize("flag", ["--changed-files", "--deleted-files"])
def test_a_path_list_that_cannot_be_read_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    code, _out, err = _cli(capsys, *_args(_index(tmp_path), flag, str(tmp_path / "missing.txt")))
    assert code == 2 and "missing.txt" in err and server.parts == []


def test_the_converter_script_refuses_a_typescript_index_without_its_checkout(
    tmp_path: Path,
) -> None:
    """`scip_to_delta.py` gives the refusal `loom scip-upload` gives, not a traceback."""
    import subprocess
    import sys

    from tests.unit.test_scip_ts_kind_prepass import _CONVERTER

    root, index = _ts_index(tmp_path)
    moved = tmp_path / "moved.scip"
    index.rename(moved)
    shutil.rmtree(root)
    proc = subprocess.run(
        [
            sys.executable,
            str(_CONVERTER),
            "--index",
            str(moved),
            "--commit",
            SHA,
            "--dry-run",
            str(tmp_path / "d.json"),
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1 and "pass --source-root" in proc.stderr
    assert "Traceback" not in proc.stderr and not (tmp_path / "d.json").exists()


def test_interleaved_conversions_keep_their_own_scheme_state(tmp_path: Path) -> None:
    """A clang conversion prepared while a TypeScript one is half written, in another
    thread, does not change what the TypeScript one writes."""
    from loom.scip.scip_to_delta import DeltaStream, write_delta

    root, index = _ts_index(tmp_path)

    def ts_text() -> str:
        stream = DeltaStream(str(index), None, [], SHA, "", source_root=str(root), full=True)
        out = io.StringIO()
        files = stream.files
        first = next(files)
        worker = threading.Thread(
            target=lambda: DeltaStream(str(_index(tmp_path, "clang.scip")), None, [], SHA, "")
        )
        worker.start()
        worker.join()
        stream.files = itertools.chain([first], files)
        write_delta(stream, out)
        return out.getvalue()

    alone = io.StringIO()
    write_delta(DeltaStream(str(index), None, [], SHA, "", source_root=str(root), full=True), alone)
    delta = json.loads(alone.getvalue())
    assert all(f["symbols"] for f in delta["files"])
    assert ts_text() == alone.getvalue()


def test_the_documented_command_runs_with_the_sdk_alone() -> None:
    """The SDK has no console script: the pages for a build host name
    `python -m loom scip-upload`."""
    root = Path(__file__).resolve().parents[2]
    for page in (
        "docs/operations/code-index-operations.md",
        "scripts/scip_harness/README.md",
        "sdk/python/README.md",
    ):
        text = (root / page).read_text()
        assert "scip-upload" in text, page
        assert re.findall(r"(?<!-m )\bloom scip-upload --", text) == [], page


_GO_MOD = "example.com/mono/api"
_RUN = "package main\n\nfunc Run() {}\n"
GO = ("--producer", "go")  # after `_args`, whose producer is clang: the last one counts


def _go_index(tmp_path: Path, module: str, files: dict[str, str]) -> tuple[Path, Path]:
    """A repository checkout holding one Go module at `module` ("" the root) with
    `files` (module-relative name: source), and scip-go's index of it: each file defines
    the function its source declares."""
    pb = _pb()
    repo = tmp_path / "repo"
    mdir = repo / module if module else repo
    mdir.mkdir(parents=True)
    (mdir / "go.mod").write_text(f"module {_GO_MOD}\n")
    index = pb.Index()
    index.metadata.project_root = mdir.as_uri()
    for name, text in files.items():
        (mdir / name).write_text(text)
        fn = re.search(r"func (\w+)", text)
        assert fn is not None
        doc = index.documents.add()
        doc.relative_path = name
        occ = doc.occurrences.add()
        occ.symbol = f"scip-go gomod {_GO_MOD} v0 `{_GO_MOD}`/{fn.group(1)}()."
        occ.symbol_roles = pb.SymbolRole.Definition
        occ.range.extend([text.count("\n", 0, fn.start()), 5, 8])
    out = tmp_path / "index.scip"
    out.write_bytes(index.SerializeToString())
    return repo, out


def _converter_cli(tmp_path: Path, index: Path, *extra: str) -> dict[str, Any]:
    """The delta the harness's command line writes for `index`."""
    import subprocess
    import sys

    from tests.unit.test_scip_ts_kind_prepass import _CONVERTER

    out = tmp_path / "harness.json"
    proc = subprocess.run(
        [sys.executable, str(_CONVERTER), "--index", str(index), "--commit", SHA]
        + [*extra, "--dry-run", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return cast(dict[str, Any], json.loads(out.read_text()))


def _rows(delta: dict[str, Any]) -> tuple[Any, ...]:
    return (
        {f["path"]: [s["qualified_name"] for s in f["symbols"]] for f in delta["files"]},
        delta["deleted_files"],
        delta["skipped_files"],
    )


def test_a_module_below_the_root_converts_as_the_harness_converts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Go module in `services/api`: with its directory as the path prefix, the SDK's
    delta is the harness's, paths and names, and the window's deleted and skipped paths
    are repository-relative too."""
    import loom.scip.scip_to_delta as conv

    repo, index = _go_index(
        tmp_path, "services/api", {"main.go": "package main\n\nfunc Run() {}\n"}
    )
    changed = _lines(tmp_path, "changed.txt", ["services/api/main.go"])
    deleted = _lines(tmp_path, "deleted.txt", ["services/api/gone.go"])
    out = tmp_path / "sdk.json"
    write_delta_file(
        index,
        out,
        commit=SHA,
        producer="scip-go",
        changed_files=["services/api/main.go"],
        deleted_files=["services/api/gone.go"],
        source_root=repo,
        path_prefix="services/api",
    )
    sdk = json.loads(out.read_text())
    assert _rows(sdk) == (
        {"services/api/main.go": ["services.api.main::Run"]},
        ["services/api/gone.go"],
        [],
    )
    window = ("--changed-files", str(changed), "--deleted-files", str(deleted))
    harness = _converter_cli(
        tmp_path, index, "--path-prefix", "services/api", "--source-root", str(repo), *window
    )
    assert _rows(harness) == _rows(sdk)
    # the command, and a document the conversion skips: listed under its repository path
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))

    def fails(doc: Any, run: Any) -> Any:
        raise KeyError("boom")

    monkeypatch.setattr(conv, "_convert_document", fails)
    code, _out, err = _cli(
        capsys,
        *_args(index, *GO, "--path-prefix", "services/api", "--source-root", str(repo), *window),
    )
    assert code == 0, err
    sent = json.loads(server.payload())
    assert (sent["skipped_files"], sent["deleted_files"]) == (
        ["services/api/main.go"],
        ["services/api/gone.go"],
    )


def test_a_window_path_outside_the_module_is_not_the_modules(tmp_path: Path) -> None:
    """Root `main.go` changed and root `untouched.go` deleted, both names also files of
    the module in `services/api`: neither is the module's, so the delta neither converts
    the module's `main.go` nor tombstones its `untouched.go`; the module's own deletion
    stays. The harness's command line writes the same delta."""
    repo, index = _go_index(
        tmp_path,
        "services/api",
        {
            "main.go": "package main\n\nfunc Run() {}\n",
            "untouched.go": "package main\n\nfunc Keep() {}\n",
        },
    )
    changed = ["main.go"]
    deleted = ["untouched.go", "services/api/gone.go"]
    out = tmp_path / "sdk.json"
    write_delta_file(
        index,
        out,
        commit=SHA,
        producer="scip-go",
        changed_files=changed,
        deleted_files=deleted,
        source_root=repo,
        path_prefix="services/api",
    )
    sdk = json.loads(out.read_text())
    assert _rows(sdk) == ({}, ["services/api/gone.go"], [])
    harness = _converter_cli(
        tmp_path,
        index,
        "--path-prefix",
        "services/api",
        "--source-root",
        str(repo),
        "--changed-files",
        str(_lines(tmp_path, "changed.txt", changed)),
        "--deleted-files",
        str(_lines(tmp_path, "deleted.txt", deleted)),
    )
    assert _rows(harness) == _rows(sdk)


def test_a_path_prefix_without_the_repository_checkout_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The index's own project root is the module's directory: read as the repository's,
    the package clauses would come from the wrong place."""
    _repo, index = _go_index(
        tmp_path, "services/api", {"main.go": "package main\n\nfunc Run() {}\n"}
    )
    with pytest.raises(ValueError, match="needs the repository checkout"):
        write_delta_file(
            index, tmp_path / "d.json", commit=SHA, producer="scip-go", path_prefix="services/api"
        )
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    code, _out, err = _cli(capsys, *_args(index, *GO, "--path-prefix", "services/api"))
    assert code == 2 and "needs the repository checkout" in err and server.parts == []


@pytest.mark.parametrize("named", ["", "missing"])
def test_a_path_prefix_needs_a_source_root_that_is_a_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    """`source_root` names no directory: refused, and the command exits 2 with nothing
    sent. A window that only deletes reads no source and needs none."""
    _repo, index = _go_index(tmp_path, "services/api", {"main.go": _RUN})
    source_root = str(tmp_path / named) if named else ""
    said = "is not a directory" if named else "needs the repository checkout"
    out = tmp_path / "d.json"
    module: dict[str, Any] = {"commit": SHA, "producer": "scip-go", "path_prefix": "services/api"}
    for window in ({}, {"changed_files": ["services/api/main.go"]}):
        with pytest.raises(ValueError, match=said):
            write_delta_file(index, out, source_root=source_root, **module, **window)
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = _args(index, *GO, "--path-prefix", "services/api", "--source-root", source_root)
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and said in err and server.parts == []
    write_delta_file(index, out, changed_files=[], deleted_files=["services/api/gone.go"], **module)
    assert _rows(json.loads(out.read_text())) == ({}, ["services/api/gone.go"], [])


@pytest.mark.parametrize("held", ["go.mod", "nothing"])
def test_a_go_package_the_checkout_lacks_is_named_as_the_harness_names_it(
    tmp_path: Path, held: str
) -> None:
    """The checkout lost `services/api/main.go` after the index was built (`package main`),
    with or without the module's `go.mod`: the directory's name stands in for the package
    clause, and the harness's command line writes the same delta."""
    repo, index = _go_index(tmp_path, "services/api", {"main.go": _RUN})
    (repo / "services/api/main.go").unlink()
    if held == "nothing":
        shutil.rmtree(repo / "services")
    out = tmp_path / "sdk.json"
    write_delta_file(
        index, out, commit=SHA, producer="scip-go", source_root=repo, path_prefix="services/api"
    )
    sdk = json.loads(out.read_text())
    assert _rows(sdk) == ({"services/api/main.go": ["services.api.api::Run"]}, [], [])
    root = ("--path-prefix", "services/api", "--source-root", str(repo))
    assert _rows(_converter_cli(tmp_path, index, *root)) == _rows(sdk)


@pytest.mark.parametrize(
    ("argument", "path"),
    [
        ("path_prefix", "./services/api"),
        ("path_prefix", "services//api"),
        ("path_prefix", "services/web/../api"),
        ("path_prefix", "."),
        ("path_prefix", "/repo/services/api"),
        ("changed_files", "./services/api/main.go"),
        ("deleted_files", "./services/api/gone.go"),
        ("deleted_files", "/repo/services/api/gone.go"),
    ],
)
def test_a_path_not_spelled_as_git_lists_it_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argument: str,
    path: str,
) -> None:
    """A leading `./` matched no document and no deletion of the module, so the window was
    empty. The prefix and both lists are refused, and the command exits 2 with nothing
    sent; the same call with git's spelling converts."""
    repo, index = _go_index(tmp_path, "services/api", {"main.go": _RUN})
    out = tmp_path / "d.json"
    named: dict[str, Any] = {
        "path_prefix": "services/api/",
        "changed_files": ["services/api/main.go"],
        "deleted_files": ["services/api/gone.go"],
    }

    def convert(**kw: Any) -> None:
        write_delta_file(index, out, commit=SHA, producer="scip-go", source_root=repo, **kw)

    bad = {**named, argument: path if argument == "path_prefix" else [path]}
    with pytest.raises(ValueError, match="is not a path as git lists it"):
        convert(**bad)
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    argv = _args(index, *GO, "--source-root", str(repo), "--path-prefix", bad["path_prefix"])
    for flag, key in (("--changed-files", "changed_files"), ("--deleted-files", "deleted_files")):
        argv += [flag, str(_lines(tmp_path, f"{key}.txt", bad[key]))]
    code, _out, err = _cli(capsys, *argv)
    assert code == 2 and "is not a path as git lists it" in err and server.parts == []
    convert(**named)
    assert _rows(json.loads(out.read_text())) == (
        {"services/api/main.go": ["services.api.main::Run"]},
        ["services/api/gone.go"],
        [],
    )


def test_a_cxx_modules_index_does_not_speak_for_the_repository(tmp_path: Path) -> None:
    """A repository with two C++ modules and an index of `native` alone: without a window it
    would claim `ctor_calls` and `full` for both. It converts with the module's files named,
    claiming neither, or with `full` from a caller whose index covers the repository."""
    from tests.unit.test_scip_to_delta_skip import _overload_index

    index, checkout = _overload_index(tmp_path, bad=False)
    repo = tmp_path / "repo"
    (repo / "sibling").mkdir(parents=True)
    (repo / "sibling" / "b.cpp").write_text("void b() {}\n")
    checkout.rename(repo / "native")
    out = tmp_path / "d.json"

    def convert(**kw: Any) -> dict[str, Any]:
        write_delta_file(
            index,
            out,
            commit=SHA,
            producer="scip-clang",
            source_root=repo,
            path_prefix="native",
            **kw,
        )
        return cast(dict[str, Any], json.loads(out.read_text()))

    with pytest.raises(ValueError, match="needs changed_files, or full"):
        convert()
    assert not out.exists()
    whole = convert(full=True)
    assert whole["features"] == ["ctor_calls", "full"]
    window = convert(changed_files=[f["path"] for f in whole["files"]])
    assert window["files"] == whole["files"] and "features" not in window


@pytest.mark.parametrize(("built", "named"), [("clang", "go"), ("go", "clang"), ("go", "python")])
def test_an_index_another_producer_built_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    built: str,
    named: str,
) -> None:
    """The producer names the tier whose watermark the apply moves: an index of another
    indexer is refused before a part is sent. An index with no symbol (a window that only
    deletes) goes with any of them."""
    index = _index(tmp_path) if built == "clang" else _go_index(tmp_path, "", {"a.go": _RUN})[1]
    out = tmp_path / "d.json"
    said = f"not {PRODUCERS[named]}'s"
    with pytest.raises(ValueError, match=said):
        write_delta_file(index, out, commit=SHA, producer=PRODUCERS[named])
    assert not out.exists()
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    code, _out, err = _cli(capsys, *_args(index, "--producer", named))
    assert code == 2 and said in err and server.parts == []
    index.write_bytes(b"")
    write_delta_file(
        index,
        out,
        commit=SHA,
        producer=PRODUCERS[named],
        changed_files=[],
        deleted_files=["gone.x"],
    )
    assert _rows(json.loads(out.read_text())) == ({}, ["gone.x"], [])


@pytest.mark.parametrize("producer", ["go", "scip-jvm", "ci@host"])
def test_a_producer_the_upload_does_not_name_is_refused(tmp_path: Path, producer: str) -> None:
    """The server reads a name it does not know as the C++ tier's."""
    with pytest.raises(ValueError, match="producer must be one of"):
        write_delta_file(_index(tmp_path), tmp_path / "d.json", commit=SHA, producer=producer)


@pytest.mark.parametrize("generated", ["module", "root"])
def test_exclude_generated_reads_the_modules_file_under_a_path_prefix(
    tmp_path: Path, generated: str
) -> None:
    """`services/api/status.go` and a root `status.go`, one of them generated: whether
    the module's document is left out is read from the module's file. Generated in the
    module only (no root file) it is left out; generated at the root only it stays. The
    harness's command line writes the same delta."""
    mark = "// Code generated by tool. DO NOT EDIT.\n\n"
    status = "package main\n\nfunc Ok() {}\n"
    in_module = generated == "module"
    repo, index = _go_index(
        tmp_path,
        "services/api",
        {
            "main.go": "package main\n\nfunc Run() {}\n",
            "status.go": mark + status if in_module else status,
        },
    )
    if not in_module:
        (repo / "status.go").write_text(mark + status)
    out = tmp_path / "sdk.json"
    write_delta_file(
        index,
        out,
        commit=SHA,
        producer="scip-go",
        source_root=repo,
        path_prefix="services/api",
        exclude_generated=True,
    )
    expected = {"services/api/main.go": ["services.api.main::Run"]}
    if not in_module:
        expected["services/api/status.go"] = ["services.api.main::Ok"]
    sdk = json.loads(out.read_text())
    assert _rows(sdk) == (expected, [], [])
    root = ("--path-prefix", "services/api", "--source-root", str(repo))
    assert _rows(_converter_cli(tmp_path, index, *root, "--exclude-generated")) == _rows(sdk)


def test_a_clang_index_under_a_path_prefix_reads_the_modules_source(tmp_path: Path) -> None:
    """The constructor call `make_shared<Foo>` in `native/src/a.cpp` is read from the
    repository checkout's `native/src/a.cpp`: the edge is the one the same index gives
    with no prefix on the module's own directory."""
    from tests.unit.test_scip_to_delta_skip import _overload_index

    index, checkout = _overload_index(tmp_path, bad=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    checkout.rename(repo / "native")
    out = tmp_path / "d.json"

    def edges(root: Path, prefix: str) -> dict[str, list[str]]:
        write_delta_file(
            index,
            out,
            commit=SHA,
            producer="scip-clang",
            source_root=root,
            path_prefix=prefix,
            full=True,
        )
        files = json.loads(out.read_text())["files"]
        return {f["path"]: [e["to_qualified_name"] for e in f["edges"]] for f in files}

    under = edges(repo, "native")
    assert "DB::Foo::Foo" in under["native/src/a.cpp"]
    assert under == {f"native/{p}": e for p, e in edges(repo / "native", "").items()}


@pytest.mark.parametrize("exclude", [False, True])
def test_exclude_generated_leaves_out_a_generated_go_file_as_the_harness_does(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    exclude: bool,
) -> None:
    """`status.go` carries Go's generated-file header before its package clause: with
    the exclusion on, the SDK and the command leave it out as the harness does; off,
    every one emits it."""
    repo, index = _go_index(
        tmp_path,
        "",
        {
            "main.go": "package status\n\nfunc Run() {}\n",
            "status.go": "// Code generated by tool. DO NOT EDIT.\n\npackage status\n\nfunc Ok() {}\n",
        },
    )
    out = tmp_path / "sdk.json"
    write_delta_file(index, out, commit=SHA, producer="scip-go", exclude_generated=exclude)
    sdk = json.loads(out.read_text())
    expected = {"main.go": ["root.status::Run"]}
    if not exclude:
        expected["status.go"] = ["root.status::Ok"]
    assert _rows(sdk)[0] == expected
    flag = ("--exclude-generated",) if exclude else ()
    assert _rows(_converter_cli(tmp_path, index, *flag)) == _rows(sdk)
    server = _wired(monkeypatch, tmp_path, _Server(APPLIED))
    code, _out, err = _cli(capsys, *_args(index, *GO, "--source-root", str(repo), *flag))
    assert code == 0, err
    assert sorted(f["path"] for f in json.loads(server.payload())["files"]) == sorted(expected)
