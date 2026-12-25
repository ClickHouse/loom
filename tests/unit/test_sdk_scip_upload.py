"""`loom.scip` and `loom scip-upload` (the Python SDK's command): a whole index converted
as the harness converts it, a delta file sent in parts under one batch, and the exit code
of its apply. The server is an `httpx.MockTransport`."""

from __future__ import annotations

import ast
import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from loom import cli, scip

from server.cli.login import SDK_COMMANDS
from tests.unit import test_scip_ts_kind_prepass as typescript
from tests.unit.test_cli_curator import _wired
from tests.unit.test_scip_to_delta_cli import _index, _pb

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "scripts" / "scip_harness"
SHA, BASE = "a" * 40, "b" * 40


class _Server:
    """Keeps each part, and answers each status question with `status`."""

    def __init__(self, status: str = "applied", refuse: int = 0) -> None:
        self.status, self.refuse = status, refuse
        self.parts: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v1/code.scip_ingest":
            if self.refuse:
                return httpx.Response(self.refuse, json={"code": "validation", "message": "no"})
            self.parts.append(body)
            return httpx.Response(200, json={"batch_id": body["batch_id"]})
        assert request.url.path == "/v1/code.scip_status"
        assert body["batch_id"] == self.parts[0]["batch_id"]
        error = "bad delta" if self.status == "failed" else ""
        return httpx.Response(200, json={"status": self.status, "error": error})


def _delta(tmp_path: Path, **fields: Any) -> Path:
    path = tmp_path / "delta.json"
    path.write_text(json.dumps({"commit": SHA, "files": [], **fields}, ensure_ascii=False))
    return path


def _run(source: str, path: Path, *extra: str, producer: str = "scip-clang") -> int:
    argv = ["scip-upload", source, str(path), "--namespace", "api", "--producer", producer]
    return cli.main([*argv, *extra])


def _one_function(tmp_path: Path, scheme: str, path: str, source: str, symbol: str) -> Path:
    """A checkout of one file and the index of the function its first line defines."""
    (tmp_path / path).write_text(source)
    index = _pb().Index()
    index.metadata.project_root = tmp_path.as_uri()
    doc = index.documents.add()
    doc.relative_path = path
    occ = doc.occurrences.add()
    occ.symbol, occ.symbol_roles = f"{scheme} {symbol}", 1
    occ.range.extend([0, 4, 7])
    occ.enclosing_range.extend([0, 0, 1, 1])
    out = tmp_path / "index.scip"
    out.write_bytes(index.SerializeToString())
    return out


def _built(producer: str, root: Path) -> Path:
    if producer == "scip-clang":
        source = "int run() { return 1; }\nint use() { return run(); }\n"
        index = _pb().Index()
        index.metadata.project_root = root.as_uri()
        doc = index.documents.add(relative_path="a.cpp", language="cpp")
        for row, name, role in [(0, "run", 1), (1, "use", 1), (1, "run", 0)]:
            col = source.splitlines()[row].index(name)
            occ = doc.occurrences.add(
                symbol=f"cxx . . $ {name}(a81648bb8024aece).", symbol_roles=role
            )
            occ.range.extend([row, col, col + len(name)])
        (root / "a.cpp").write_text(source)
        path = root / "index.scip"
        path.write_bytes(index.SerializeToString())
        return path
    if producer == "scip-typescript":
        typescript._checkout(root)
        return typescript._index(root, "index.scip", members="ab")
    if producer == "scip-go":
        return _one_function(
            root, producer, "a.go", "func Run() {\n}\npackage a\n", "gomod x v0 `x`/Run()."
        )
    return _one_function(root, producer, "a.py", "def run():\n  1\n", "python a 0 `a`/run().")


# What each language's script passes the converter for a whole index of one root.
_HARNESS_ARGS = {
    "scip-clang": ["--full"],
    "scip-go": ["--source-root", "{root}", "--source-root-is-checkout"]
    + ["--path-prefix", "", "--exclude-generated", "--full"],
    "scip-python": ["--source-root", "{root}"],
    "scip-typescript": ["--source-root", "{root}", "--full"],
}


@pytest.mark.parametrize("producer", scip.PRODUCERS)
def test_an_index_converts_as_the_harness_converts_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, producer: str
) -> None:
    """Byte for byte, from the files the build hook ships and nothing beside them."""
    root = tmp_path / "checkout"
    root.mkdir()
    index = _built(producer, root)
    harness = [a.format(root=root) for a in _HARNESS_ARGS[producer]]
    argv = [sys.executable, str(HARNESS / "scip_to_delta.py"), "--index", str(index)]
    argv += ["--commit", SHA, "--producer", producer, "--dry-run", str(tmp_path / "harness.json")]
    subprocess.run([*argv, *harness], check=True)

    hook = ast.parse((ROOT / "sdk" / "python" / "hatch_build.py").read_text())
    shipped = next(ast.literal_eval(n.value) for n in hook.body if isinstance(n, ast.Assign))
    for name in shipped:
        (tmp_path / "package" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(HARNESS / name, tmp_path / "package" / name)
    monkeypatch.setattr(scip, "_CONVERTERS", (tmp_path / "package" / "scip_to_delta.py",))
    scip.convert(index, tmp_path / "ours.json", producer=producer, commit=SHA)

    ours = (tmp_path / "ours.json").read_bytes()
    assert ours == (tmp_path / "harness.json").read_bytes()
    assert any(f["symbols"] for f in json.loads(ours)["files"])
    if producer == "scip-clang":
        [edge] = json.loads(ours)["files"][0]["edges"]
        assert (edge["from_qualified_name"], edge["to_qualified_name"]) == ("use", "run")


def test_a_delta_file_is_sent_as_it_is_in_parts_of_one_batch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    monkeypatch.setenv("LOOM_ENTRY_LEASE_HOLDER", "host:1:x")
    delta = _delta(tmp_path, base=BASE, deleted_files=["src/€€€.py", "gone.py"])
    assert _run("--delta", delta, "--part-bytes", "10", producer="scip-python") == 0
    parts = server.parts
    batch = parts[0]["batch_id"]
    assert [p["seq"] for p in parts] == list(range(len(parts))) and len(parts) > 10
    assert "".join(p["payload"] for p in parts).encode() == delta.read_bytes()
    assert all(len(p["payload"].encode()) <= 10 for p in parts)
    same = ("batch_id", "total_parts", "commit_sha", "base_sha", "producer", "entry_lease_holder")
    assert {tuple(p[k] for k in same) for p in parts} == {
        (batch, len(parts), SHA, BASE, "scip-python", "host:1:x")
    }
    assert capsys.readouterr().out == f"batch {batch}: sent\nbatch {batch}: applied\n"


def test_the_default_part_fits_the_servers_default_cap() -> None:
    from server.settings import Settings

    assert scip.PART_BYTES < Settings.model_fields["code_scip_max_part_bytes"].default


@pytest.mark.parametrize(
    ("status", "wait", "code", "said"),
    [
        ("failed", "5", 1, ": failed: bad delta"),
        ("pending", "0.01", 1, "code_scip_apply worker"),
        ("pending", "0", 0, ": sent"),
    ],
)
def test_the_exit_code_says_how_the_apply_ended(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    status: str,
    wait: str,
    code: int,
    said: str,
) -> None:
    _wired(monkeypatch, tmp_path, _Server(status))
    assert _run("--delta", _delta(tmp_path), "--wait", wait) == code
    assert said in capsys.readouterr().out


@pytest.mark.parametrize("answers", [["applied"], ["pending", "applied"]])
async def test_an_answer_past_the_bound_is_not_waited_for(
    monkeypatch: pytest.MonkeyPatch, answers: list[str]
) -> None:
    """The first question, or one after a `pending`, whose answer comes too late."""
    left = list(answers)

    async def scip_status(body: dict[str, Any]) -> dict[str, Any]:
        status = left.pop(0)
        if status == "applied":
            await asyncio.sleep(30)
        return {"batch_id": body["batch_id"], "status": status}

    monkeypatch.setattr(scip, "POLL_S", 0.001)
    code = SimpleNamespace(scip_status=scip_status)
    agent: Any = SimpleNamespace(client=SimpleNamespace(code=code))
    answer = await scip.wait(agent, "b1", namespace="api", seconds=0.2)
    assert (answer["batch_id"], answer["status"], left) == ("b1", "pending", [])


def test_an_index_is_converted_and_sent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert "scip-upload" in cli.COMMANDS and "scip-upload" in SDK_COMMANDS
    server = _wired(monkeypatch, tmp_path, _Server())
    assert _run("--index", _index(tmp_path), "--commit", SHA) == 0
    sent = json.loads("".join(p["payload"] for p in server.parts))
    assert (sent["commit"], [f["path"] for f in sent["files"]]) == (SHA, ["src/a.cpp", "src/b.cpp"])


def test_what_cannot_be_sent_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    index = _index(tmp_path)

    def said(source: str, path: Path, *extra: str, producer: str = "scip-clang") -> str:
        assert _run(source, path, *extra, producer=producer) == 2
        assert server.parts == []
        return capsys.readouterr().err

    assert "needs --commit" in said("--index", index)
    assert "goes with --index" in said("--delta", _delta(tmp_path), "--source-root", ".")
    assert f"commit {SHA}, not {BASE}" in said("--delta", _delta(tmp_path), "--commit", BASE)
    assert "scip-clang symbols" in said("--index", index, "--commit", SHA, producer="scip-go")
    assert "not a SCIP delta" in said("--delta", index)
    index.write_bytes(b"")  # what an indexer that failed can leave
    assert "no file of" in said("--index", index, "--commit", SHA)
    index.write_bytes(b"\xff\xff\xff")
    assert "exit status 1" in said("--index", index, "--commit", SHA)
    server.refuse = 422
    assert "scip-upload" in said("--delta", _delta(tmp_path))


def test_the_producer_is_checked_against_every_symbol_and_the_known_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    py = {"path": "a.py", "symbols": [{"scip_symbol": "scip-python python p 1 a/"}]}
    go = {"path": "b.go", "symbols": [{"scip_symbol": "scip-go gomod m 1 b/"}]}
    for files in ([py, go], [go, py]):
        delta = _delta(tmp_path, files=files)
        assert _run("--delta", delta, producer="scip-python") == 2
    cxx = {"path": "c.cc", "symbols": [{"scip_symbol": "cxx . . $ c#"}]}
    assert _run("--delta", _delta(tmp_path, files=[py, cxx]), producer="scip-python") == 2
    with pytest.raises(ValueError, match="unknown producer scip-pyton"):
        scip._read(_delta(tmp_path, files=[]), "scip-pyton", "")  # what `send` runs first
    assert server.parts == []
    gone = _delta(tmp_path, files=[{"path": "old.py", "deleted": True}])  # no `symbols`
    assert _run("--delta", gone, producer="scip-python") == 0


def test_an_index_whose_definitions_all_vanish_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--source-root` that is not the checkout holds no workspace package, so the
    converter drops every TypeScript symbol; applied, the delta would remove the rows of
    every file it names."""
    server = _wired(monkeypatch, tmp_path, _Server())
    index = _built("scip-typescript", tmp_path)
    (tmp_path / "empty").mkdir()
    sent = ("--index", index, "--commit", SHA, "--source-root")
    assert _run(*sent, str(tmp_path / "empty"), producer="scip-typescript") == 2
    assert server.parts == []
    assert f"the checkout of {SHA}" in capsys.readouterr().err
    assert _run(*sent, str(tmp_path), producer="scip-typescript") == 0
    assert len(server.parts) == 1


@pytest.mark.parametrize("scheme", ["scip-java", "semanticdb", "scip"])
def test_jvm_symbols_are_not_sent_under_another_producer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scheme: str
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    symbol = "maven maven/com.acme/lib 1.0 com/acme/Greeter#greet()."
    index = _one_function(tmp_path, scheme, "Greeter.java", "void greet() {\n}\n", symbol)
    assert _run("--index", index, "--commit", SHA, producer="scip-python") == 2
    py = {"path": "a.py", "symbols": [{"scip_symbol": "scip-python python p 1 a/"}]}
    jvm = {"path": "Greeter.java", "symbols": [{"scip_symbol": f"{scheme} {symbol}"}]}
    assert _run("--delta", _delta(tmp_path, files=[py, jvm]), producer="scip-python") == 2
    assert server.parts == []


def test_a_jvm_delta_of_deletions_alone_is_not_sent_under_another_producer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It holds no symbol: its version is what tells it from another tier's deletions."""
    server = _wired(monkeypatch, tmp_path, _Server())
    (tmp_path / "index.scip").write_bytes(b"")
    (tmp_path / "gone.txt").write_bytes(b"Greeter.java\0")
    argv = [sys.executable, str(HARNESS / "scip_to_delta.py"), "--commit", SHA]
    argv += ["--index", str(tmp_path / "index.scip"), "--deleted-files", str(tmp_path / "gone.txt")]
    delta = tmp_path / "delta.json"
    for producer, code in (("scip-jvm", 2), ("scip-python", 0)):
        subprocess.run([*argv, "--producer", producer, "--dry-run", str(delta)], check=True)
        assert json.loads(delta.read_bytes())["deleted_files"] == ["Greeter.java"]
        assert _run("--delta", delta, producer="scip-python") == code
        assert len(server.parts) == (code == 0)


@pytest.mark.parametrize("namespace", ["", " \t"])
def test_a_blank_namespace_is_refused_before_the_first_part(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, namespace: str
) -> None:
    """The server would read it as its default code namespace."""
    server = _wired(monkeypatch, tmp_path, _Server())
    assert _run("--delta", _delta(tmp_path), "--namespace", namespace) == 2
    assert server.parts == []


@pytest.mark.parametrize("wait", ["-1", "inf", "nan"])
def test_a_wait_that_is_no_duration_is_refused_before_the_first_part(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wait: str
) -> None:
    server = _wired(monkeypatch, tmp_path, _Server())
    with pytest.raises(SystemExit) as stopped:
        _run("--delta", _delta(tmp_path), "--wait", wait)
    assert (stopped.value.code, server.parts) == (2, [])
