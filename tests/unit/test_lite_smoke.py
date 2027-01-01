"""The packaged Lite smoke starts Lite in the org its agent names. Its exercise requires
both a search hit and a ready document, and returns the ingestion's id for the restored copy
to look up. Its ephemeral pair requires each instance to hold its own memory alone and to
leave no directory."""

from __future__ import annotations

import os
import runpy
import sys
import tempfile
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest

from scripts.gates import lite_smoke


@pytest.mark.parametrize(
    ("value", "org"),
    [(None, "dev"), ("", "dev"), ("   ", "dev"), ("acme", "acme"), (" acme", "acme")],
)
def test_the_smoke_pins_the_org_its_agent_names_for_lite(
    monkeypatch: pytest.MonkeyPatch, value: str | None, org: str
) -> None:
    """Lite takes LOOM_SELF_SIGNUP_ORG from the environment it inherits over its settings
    files, so the smoke sets it there to the org its agent names before it starts Lite."""
    names: list[str] = []

    @contextmanager
    def ephemeral() -> Iterator[str]:
        names.append(os.environ["LOOM_SELF_SIGNUP_ORG"])
        yield f"http://127.0.0.1:{7800 + len(names)}"

    def agent(*, org: str, **kwargs: object) -> None:
        names.append(org)
        raise RuntimeError("the agent is made")

    # runpy runs the script in a fresh namespace, whose `from loom import Agent, lite` reads
    # these.
    monkeypatch.setattr("loom.lite.ephemeral", ephemeral)
    monkeypatch.setattr("loom.Agent", agent)
    monkeypatch.setattr(sys, "argv", ["lite_smoke.py", "--pair"])
    with patch.dict(os.environ):
        os.environ.pop("LOOM_SELF_SIGNUP_ORG", None)
        if value is not None:
            os.environ["LOOM_SELF_SIGNUP_ORG"] = value
        with pytest.raises(RuntimeError, match="the agent is made"):
            runpy.run_path(lite_smoke.__file__, run_name="__main__")
    assert names == [org, org, org]


@pytest.mark.parametrize(
    ("hit", "state", "failure"),
    [
        ("deploy_window", "ready", ""),
        ("other_memory", "ready", "other_memory"),
        ("deploy_window", "failed", "failed"),
    ],
)
async def test_lite_smoke_requires_the_written_memory_and_ingested_document(
    monkeypatch: pytest.MonkeyPatch, hit: str, state: str, failure: str
) -> None:
    ingest_file = AsyncMock(return_value={"state": state, "ingestion_id": "ingestion-1"})
    set_ = AsyncMock()
    uri, text, word = lite_smoke.UNSPACED
    add = AsyncMock()
    search = AsyncMock(return_value=[SimpleNamespace(source_uri=uri)])

    @asynccontextmanager
    async def agent(**kwargs):
        yield SimpleNamespace(
            memory=SimpleNamespace(
                set=set_,
                search=AsyncMock(return_value=[SimpleNamespace(memory_key=hit)]),
            ),
            knowledge=SimpleNamespace(add=add, search=search, ingest_file=ingest_file),
        )

    monkeypatch.setattr(lite_smoke, "Agent", agent)
    expected = pytest.raises(AssertionError, match=failure) if failure else nullcontext()
    with expected:
        ingestion_id = await lite_smoke.exercise("http://127.0.0.1:1")
    if not failure:
        assert ingestion_id == "ingestion-1"
    # The search reads the memory's vector, which the write's verdict waits for.
    set_.assert_awaited_once_with("deploy_window", ANY, wait_for_verdict=True)
    if hit == "deploy_window":
        add.assert_awaited_once_with(text, source_uri=uri)
        search.assert_awaited_once_with(word, search_mode="lexical")
        ingest_file.assert_awaited_once_with(lite_smoke.DOCUMENT, timeout_s=300)
    else:
        add.assert_not_awaited()
        search.assert_not_awaited()
        ingest_file.assert_not_awaited()


@pytest.fixture(autouse=True)
def _temporary_files_under_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The ephemeral pair runs under a directory it makes in the system's temporary one."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def _pair(
    monkeypatch: pytest.MonkeyPatch, *, leaks: bool, leftover: str = "", sdk_leftover: bool = False
) -> list[dict[str, str]]:
    """Run `ephemeral_pair` over two fake Lites, each a store of its own unless one
    `leaks` into the other, that leave `leftover` under their temporary directory, or
    whose start leaves the directory the SDK made in this process (`sdk_leftover`); what
    each start saw of the environment and of this process's temporary directory. Two
    that served and passed are a pair checked: `ephemeral_pair` returns True."""
    stores: dict[str, dict[str, str]] = {}
    seen: list[dict[str, str]] = []

    @contextmanager
    def ephemeral() -> Iterator[str]:
        url = f"http://127.0.0.1:{7801 + len(stores)}"
        stores[url] = next(iter(stores.values())) if leaks and stores else {}
        seen.append({k: os.environ.get(k, "") for k in ("HOME", "TMPDIR", _MODELS)})
        seen[-1]["tempdir"] = tempfile.gettempdir()
        if sdk_leftover:
            tempfile.mkdtemp(prefix="loom-lite-sdk-")
        try:
            yield url
        finally:
            if leftover:
                Path(os.environ["TMPDIR"], leftover).mkdir(exist_ok=True)

    @asynccontextmanager
    async def agent(*, base_url: str, **kwargs):
        store = stores[base_url]

        async def set_(memory_key: str, value: str, *, wait_for_verdict: bool = False) -> None:
            assert wait_for_verdict, "the pair searches before the write's verdict"
            store[memory_key] = value

        async def search(query: str) -> list[SimpleNamespace]:
            return [SimpleNamespace(memory_key=key) for key in store]

        yield SimpleNamespace(memory=SimpleNamespace(set=set_, search=search))

    monkeypatch.setattr(lite_smoke.lite, "ephemeral", ephemeral)
    monkeypatch.setattr(lite_smoke, "Agent", agent)
    assert lite_smoke.ephemeral_pair() is True
    return seen


_MODELS = "LOOM_LOCAL_EMBEDDING_MODEL_DIR"


def test_the_ephemeral_pair_runs_under_its_own_home_and_restores_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # the home directory on Windows
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    monkeypatch.delenv(_MODELS, raising=False)
    own_tempdir = tempfile.gettempdir()
    first, second = _pair(monkeypatch, leaks=False)
    assert first == second and first["TMPDIR"] not in ("", str(tmp_path / "t"))
    # What the SDK makes in this process goes where the Lites' own directories go.
    assert first["tempdir"] == first["TMPDIR"] and tempfile.gettempdir() == own_tempdir
    # The model the first start fetched is read from the real home, not fetched again.
    assert first[_MODELS] == str(tmp_path / ".loom" / "models")
    if sys.platform != "win32":
        assert Path(first["HOME"]).parent == Path(first["TMPDIR"]).parent != tmp_path
    assert (os.environ["HOME"], os.environ["TMPDIR"]) == (str(tmp_path), str(tmp_path / "t"))
    assert _MODELS not in os.environ and not Path(first["TMPDIR"]).exists()


def test_the_ephemeral_pair_fails_when_one_instance_holds_the_others_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match="orchard_rule"):
        _pair(monkeypatch, leaks=True)


def test_the_ephemeral_pair_fails_when_a_directory_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match=r"left \['tmp/loom-lite-left'\]"):
        _pair(monkeypatch, leaks=False, leftover="loom-lite-left")


def test_the_ephemeral_pair_fails_when_the_sdk_leaves_its_own_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(AssertionError, match=r"left \['tmp/loom-lite-sdk-"):
        _pair(monkeypatch, leaks=False, sdk_leftover=True)


def _a_start_exits(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    *,
    leaves: str = "",
    log: str = "(the end of its log)",
    serves: int = 0,
) -> list[int | str]:
    """Fake Lites of which the first `serves` serve and the next exits with `code` before
    serving, `log` the end of its output, leaving `leaves` under their temporary
    directory. The list returned holds each start made: "served", or its exit code."""
    starts: list[int | str] = []

    @contextmanager
    def ephemeral() -> Iterator[str]:
        if len(starts) < serves:
            starts.append("served")
            yield f"http://127.0.0.1:{7800 + len(starts)}"
            return
        starts.append(code)
        if leaves:
            Path(os.environ["TMPDIR"], leaves).mkdir()
        raise RuntimeError(f"Loom Lite exited with {code} without serving:\n{log}")

    monkeypatch.setattr(lite_smoke.lite, "ephemeral", ephemeral)
    return starts


@pytest.mark.parametrize(
    ("platform", "code", "log", "warned"),
    [
        ("win32", 3, "(the end of its log)", True),
        ("win32", 1, "(the end of its log)", False),
        ("linux", 3, "(the end of its log)", False),
        ("win32", 3, "Traceback (most recent call last):", False),
        ("win32", 3, '  File "x.py", line 1\nValueError\nApplication startup failed.', False),
        ("win32", 3, "! Loom Lite's server stops: its supervisor's pipe failed", False),
    ],
)
def test_only_the_boot_exit_on_windows_is_a_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    platform: str,
    code: int,
    log: str,
    warned: bool,
) -> None:
    """On Windows the first instance's exit with uvicorn's startup failure code before it
    serves, with no traceback, startup failure or stop line in the end of its output, is
    a warning, and no second instance starts. Another exit there, one that shows any of
    those, and the same exit elsewhere, fail the step. Fails when the tolerance reaches
    past that one exit."""
    monkeypatch.setattr(lite_smoke.sys, "platform", platform)
    starts = _a_start_exits(monkeypatch, code, log=log)
    if warned:
        assert lite_smoke.ephemeral_pair() is False
        warning = (
            "::warning::the first ephemeral instance: Loom Lite exited with 3 without serving:"
        )
        assert warning in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match=f"exited with {code} without serving"):
            lite_smoke.ephemeral_pair()
    assert starts == [code]


@pytest.mark.parametrize("why", ["", "its supervisor's pipe failed (6: The handle is invalid.)"])
def test_the_stop_line_the_boot_exit_looks_for_is_the_one_the_server_writes(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The smoke runs with the SDK alone, so it holds the server's own stop line as text.
    An exit 3 whose end shows the line the server writes, after a normal stop or a
    warning, fails the step. Fails when that line changes and the tolerance misses it."""
    from server.cli import _lite_child

    monkeypatch.setattr(lite_smoke.sys, "platform", "win32")
    said = f"{lite_smoke.WINDOWS_BOOT_EXIT}:\n{_lite_child.stop_line('server.cli', why)}"
    assert not lite_smoke._windows_boot_exit(RuntimeError(said))


def test_the_second_instances_boot_exit_on_windows_is_a_warning_too(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exit hits either instance of the pair in the Lite workflow's Windows runs: the
    second's is a warning as the first's is, and the pair goes unchecked. Fails when the
    tolerance covers the first instance alone, which holds a release on the second's."""
    monkeypatch.setattr(lite_smoke.sys, "platform", "win32")
    starts = _a_start_exits(monkeypatch, 3, serves=1)
    assert lite_smoke.ephemeral_pair() is False
    warning = "::warning::the second ephemeral instance: Loom Lite exited with 3 without serving:"
    assert warning in capsys.readouterr().out
    assert starts == ["served", 3]


def test_a_windows_boot_exit_that_leaves_a_directory_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lite_smoke.sys, "platform", "win32")
    _a_start_exits(monkeypatch, 3, leaves="loom-lite-left")
    with pytest.raises(AssertionError, match=r"left \['tmp/loom-lite-left'\]"):
        lite_smoke.ephemeral_pair()
