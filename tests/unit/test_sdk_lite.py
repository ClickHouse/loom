"""`loom.lite.start`: the Loom Lite serving a data directory, found through the file it
keeps there or started as its own program, with fake processes and health. And
`loom.lite.ephemeral`: a Loom Lite that keeps nothing, started for one block and stopped
with it."""

from __future__ import annotations

import json
import signal
import subprocess
from pathlib import Path
from typing import Any

import pytest
from loom import lite

URL = "http://127.0.0.1:7790"


class _Proc:
    def __init__(self, code: int | None) -> None:
        self.returncode = code

    def poll(self) -> int | None:
        return self.returncode


def _serve(monkeypatch: pytest.MonkeyPatch, answers: dict[str, tuple[int, Any]]) -> list[list[str]]:
    """Fake health answers by URL, a fake clock and Popen; the commands started."""
    started: list[list[str]] = []
    clock = [0.0]

    def tick() -> float:
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(lite, "_get", lambda url: answers.get(url, (0, None)))
    monkeypatch.setattr(lite.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(lite.time, "sleep", lambda s: None)
    monkeypatch.setattr(lite.time, "monotonic", tick)
    monkeypatch.setattr(
        lite.subprocess, "Popen", lambda argv, **kw: started.append(argv) or _Proc(None)
    )
    return started


def _lite_serves(
    answers: dict[str, tuple[int, Any]], data: Path, *, url: str = URL, pid: int = 41
) -> None:
    """`data`'s running file names server `pid` at `url`, which answers as it and is ready."""
    data.mkdir(parents=True, exist_ok=True)
    (data / "lite.json").write_text(json.dumps({"pid": 40, "server_pid": pid, "url": url}))
    answers[f"{url}/v1/health"] = (200, {"status": "ok", "instance": f"host:{pid}"})
    answers[f"{url}/v1/health/ready"] = (200, {"ready": True, "failing": []})


def test_start_finds_the_lite_running_on_the_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    _lite_serves(answers, tmp_path)
    assert lite.start(tmp_path) == URL and started == []


def test_a_degraded_lite_that_is_ready_serves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    _lite_serves(answers, tmp_path)
    answers[f"{URL}/v1/health"] = (200, {"status": "degraded", "instance": "host:41"})
    assert lite.start(tmp_path) == URL and started == []


def test_start_waits_on_a_lite_that_is_not_ready_and_names_its_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    _lite_serves(answers, tmp_path)
    answers[f"{URL}/v1/health/ready"] = (503, {"ready": False, "failing": ["migrations"]})
    with pytest.raises(TimeoutError, match=r"within 5 s \(failing: migrations\)"):
        lite.start(tmp_path, timeout_s=5)
    assert started == []  # it is this directory's Lite: no second one is started


@pytest.mark.parametrize(
    "running",
    [
        # Another process answers at the URL the file names: the file outlived its Lite.
        json.dumps({"pid": 40, "server_pid": 99, "url": URL}),
        "",  # empty, or cut short by a crash
        '{"pid": 40, "url"',
        "[1]",
    ],
)
def test_a_running_file_that_names_no_live_server_starts_lite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, running: str
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    _lite_serves(answers, tmp_path, pid=41)
    (tmp_path / "lite.json").write_text(running)
    with pytest.raises(TimeoutError):
        lite.start(tmp_path, timeout_s=3)
    assert started == [["/bin/clickhouse-loom-lite", "--path", str(tmp_path), "--port", "7777"]]


def test_start_runs_lite_on_the_directory_and_waits_for_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data = tmp_path / "app-loom"
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    polls = iter(range(3))

    def poll(self: _Proc) -> int | None:
        if next(polls, 2) == 2:  # the third poll: Lite is up and has named itself
            _lite_serves(answers, data, url="http://127.0.0.1:7781")
        return None

    monkeypatch.setattr(_Proc, "poll", poll)
    assert lite.start(data, port=7781) == "http://127.0.0.1:7781"
    assert started == [["/bin/clickhouse-loom-lite", "--path", str(data), "--port", "7781"]]
    assert data.stat().st_mode & 0o777 == 0o700 and (data / "lite.log").exists()


def test_start_defaults_to_the_directory_lite_defaults_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    _lite_serves(answers, tmp_path / "x")
    monkeypatch.setenv("LOOM_CHDB_PATH", str(tmp_path / "x"))
    assert lite.start() == URL and started == []


def test_start_runs_lite_through_uvx_at_the_sdks_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = {"uvx": "/bin/uvx"}
    monkeypatch.setattr(lite.shutil, "which", lambda name: found.get(name))
    # An interpreter Lite's wheels cover, whatever uv's default is.
    assert lite.command() == [
        "/bin/uvx",
        "--python",
        ">=3.12,<3.14",
        f"clickhouse-loom-lite=={lite.__version__}",
    ]
    found.clear()
    with pytest.raises(FileNotFoundError, match="pipx install --python 3.13 clickhouse-loom-lite"):
        lite.command()


@pytest.mark.parametrize(
    ("version", "package"),
    [
        ("1.5.0", "clickhouse-loom-lite==1.5.0"),
        # A candidate publishes no Lite: its SDK runs the newest one.
        ("1.5.0rc1", "clickhouse-loom-lite@latest"),
        ("1.5.0.dev3", "clickhouse-loom-lite@latest"),
    ],
)
def test_a_candidate_sdk_runs_the_newest_lite(version: str, package: str) -> None:
    assert lite._lite_release(version) == package


def test_start_names_the_log_when_lite_exits_without_serving(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _serve(monkeypatch, {})
    monkeypatch.setattr(
        lite.subprocess, "Popen", lambda argv, **kw: _Proc(1)
    )  # another Loom on the port
    with pytest.raises(RuntimeError, match="could not be installed, or port 7777 is taken") as e:
        lite.start(tmp_path)
    assert str(tmp_path / "lite.log") in str(e.value)


def test_start_gives_up_past_its_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _serve(monkeypatch, {})
    with pytest.raises(TimeoutError, match="within 5 s; see"):
        lite.start(tmp_path, timeout_s=5)


def test_start_on_port_0_asks_lite_for_a_free_port_and_takes_the_one_it_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: dict[str, tuple[int, Any]] = {}
    started = _serve(monkeypatch, answers)
    monkeypatch.setattr(
        _Proc, "poll", lambda self: _lite_serves(answers, tmp_path, url="http://127.0.0.1:7802")
    )
    assert lite.start(tmp_path, port=0) == "http://127.0.0.1:7802"
    assert started == [["/bin/clickhouse-loom-lite", "--path", str(tmp_path), "--port", "0"]]


def test_start_on_port_0_blames_no_port_when_lite_exits_without_serving(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _serve(monkeypatch, {})
    monkeypatch.setattr(lite.subprocess, "Popen", lambda argv, **kw: _Proc(1))
    with pytest.raises(RuntimeError, match=r"\(Lite could not be installed\)"):
        lite.start(tmp_path, port=0)


_SERVING = {"pid": 4000, "server_pid": 4001, "port": 7802, "url": "http://127.0.0.1:7802"}


class _Ephemeral:
    """A fake `clickhouse-loom-lite --ephemeral --ready-file FILE`: it writes FILE on its
    `serves_at`-th poll (never, for 0) and removes it when it stops, as Lite does; a
    termination signal to its supervisor or to it, or a `lite.stop` in its directory,
    stops it unless it `hangs`."""

    def __init__(
        self,
        argv: list[str],
        out: Any,
        *,
        serves_at: int = 2,
        code: int | None = None,
        path: str = "/tmp/loom-lite-x",
        hangs: bool = False,
    ) -> None:
        self.argv, self.returncode, self.hangs = argv, code, hangs
        self.ready = Path(argv[argv.index("--ready-file") + 1])
        self.known = {**_SERVING, "path": path}
        self.polls, self.serves_at = 0, serves_at
        self.asked: list[str] = []
        out.write(b"\xe2\x9c\x97 the reason Lite gave\n")

    def poll(self) -> int | None:
        self.polls += 1
        if self.returncode is None and self.polls == self.serves_at:
            self.ready.write_text(json.dumps(self.known))
        return self.returncode

    def stop(self, how: str) -> None:
        self.asked.append(how)
        if not self.hangs or how == "kill":
            self.ready.unlink(missing_ok=True)
            self.returncode = 0 if how != "kill" else -9

    def terminate(self) -> None:
        self.stop("terminate")

    def kill(self) -> None:
        self.stop("kill")

    def wait(self, timeout: float | None = None) -> int:
        self.asked.append(f"wait {timeout:g}" if timeout else "wait")
        if self.returncode is None and Path(self.known["path"], "lite.stop").exists():
            self.stop("its request file")
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.argv, timeout or 0)
        return self.returncode


def _ephemeral(monkeypatch: pytest.MonkeyPatch, **how: Any) -> list[_Ephemeral]:
    """Fake Popen, clock and `os.kill` for `lite.ephemeral`; the Lites it started."""
    started: list[_Ephemeral] = []
    clock = iter(range(10**6))
    monkeypatch.setattr(lite.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(lite.time, "sleep", lambda s: None)
    monkeypatch.setattr(lite.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(lite, "_WINDOWS", False)

    def popen(argv: list[str], **kw: Any) -> _Ephemeral:
        assert kw["stdout"] is kw["stderr"] and "start_new_session" not in kw
        started.append(_Ephemeral(argv, kw["stdout"], **how))
        return started[-1]

    def kill(pid: int, signum: int) -> None:
        assert (pid, signum) == (_SERVING["pid"], signal.SIGTERM)
        started[-1].stop("its supervisor")

    monkeypatch.setattr(lite.subprocess, "Popen", popen)
    monkeypatch.setattr(lite.os, "kill", kill)
    return started


def test_ephemeral_serves_for_its_block_and_stops_lite_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _ephemeral(monkeypatch)
    with lite.ephemeral() as url:
        (proc,) = started
        scratch = proc.ready.parent
        assert url == _SERVING["url"] and proc.asked == []
        assert proc.argv == [
            "/bin/clickhouse-loom-lite",
            "--ephemeral",
            "--port",
            "0",
            "--ready-file",
            str(scratch / "ready.json"),
        ]
        assert (scratch / "lite.log").read_bytes().startswith(b"\xe2\x9c\x97")
    # The supervisor itself is asked, whatever launcher stands before it, and waited for.
    assert proc.asked == ["its supervisor", "wait 60"] and not scratch.exists()


def test_ephemeral_on_a_named_port_asks_lite_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _ephemeral(monkeypatch)
    with lite.ephemeral(port=7790):
        assert started[0].argv[1:4] == ["--ephemeral", "--port", "7790"]


def test_ephemeral_stops_lite_when_its_block_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _ephemeral(monkeypatch)
    with pytest.raises(ZeroDivisionError), lite.ephemeral():
        1 / 0  # noqa: B018 — the block fails
    assert started[0].asked == ["its supervisor", "wait 60"]
    assert not started[0].ready.parent.exists()


def test_ephemeral_raises_with_lites_output_when_it_exits_without_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _ephemeral(monkeypatch, code=1)
    with (
        pytest.raises(RuntimeError, match="exited with 1 without serving:\n✗ the reason Lite gave"),
        lite.ephemeral(),
    ):
        pytest.fail("no Lite served")
    assert started[0].asked == ["wait 60"] and not started[0].ready.parent.exists()


def test_ephemeral_gives_up_past_its_timeout_and_stops_the_lite_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = _ephemeral(monkeypatch, serves_at=0)
    with (
        pytest.raises(TimeoutError, match="did not serve within 5 s:\n✗ the reason Lite gave"),
        lite.ephemeral(timeout_s=5),
    ):
        pytest.fail("no Lite served")
    # It named no supervisor yet: the process started is the one asked.
    assert started[0].asked == ["terminate", "wait 60"]


def test_ephemeral_kills_a_lite_that_does_not_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _ephemeral(monkeypatch, hangs=True)
    with lite.ephemeral():
        pass
    assert started[0].asked == ["its supervisor", "wait 60", "kill", "wait"]


def test_ephemeral_asks_a_windows_lite_to_stop_through_its_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started = _ephemeral(monkeypatch, path=str(tmp_path))
    monkeypatch.setattr(lite, "_WINDOWS", True)
    with lite.ephemeral():
        assert not (tmp_path / "lite.stop").exists()
    # Lite stops on the request file; a termination would leave its children running.
    assert started[0].asked == ["wait 60", "its request file"]


def test_lite_names_the_files_the_server_keeps() -> None:
    from server.cli import lite as server_lite

    assert (lite.RUNNING_FILE, lite.DEFAULT_PATH) == (server_lite.RUNNING_FILE, "~/.loom/lite")
    from server.settings.catalog import ClickHouseSettings

    default: Any = ClickHouseSettings.model_fields["chdb_path"].default
    assert default == lite.DEFAULT_PATH
