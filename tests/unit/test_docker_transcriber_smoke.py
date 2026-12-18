"""The transcriber image's smoke check: how it runs the container, what it asks and
accepts, that it removes the container it started, and that the docker smoke workflow
builds the image's `stt` target and runs it. Docker and the service are faked."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.gates import docker_transcriber_smoke as smoke

ROOT = Path(__file__).resolve().parents[2]
_TURNS = [
    {"speaker": "Speaker 1", "words": [{"text": "Hello", "start": 0.5}]},
    {"speaker": "Speaker 2", "words": [{"text": "Hi", "start": 2.0}]},
]


class _Docker:
    def __init__(self, left: str = "") -> None:
        self.calls: list[tuple[str, ...]] = []
        self.left = left

    def __call__(self, *args: str, check: bool = True) -> str:
        self.calls.append(args)
        if args[0] == "port":
            return "127.0.0.1:49153"
        if args[0] == "exec":
            return self.left
        return ""


def _answers(path: Path, **params: str) -> tuple[int, dict[str, Any]]:
    if "max_media_seconds" in params:
        return 422, {"error": {"code": "too_long"}}
    if path.name == "music_10min.opus":
        return 422, {"error": {"code": "no_speech"}}
    lost = ["visual"] if params["format"] == "video" else []
    return 200, {"transcript": {"turns": _TURNS}, "coverage": {"lost": lost}}


def _run(monkeypatch: pytest.MonkeyPatch, docker: _Docker) -> list[tuple[str, dict[str, str]]]:
    posted: list[tuple[str, dict[str, str]]] = []

    def post(base: str, token: str, path: Path, **params: str) -> tuple[int, dict[str, Any]]:
        assert base == "http://127.0.0.1:49153" and len(token) >= 16
        posted.append((path.name, params))
        return _answers(path, **params)

    monkeypatch.setattr(smoke, "_docker", docker)
    monkeypatch.setattr(smoke, "_wait_healthy", lambda base, name: None)
    monkeypatch.setattr(smoke, "_post", post)
    monkeypatch.setattr(smoke.sys, "argv", ["smoke", "loom-transcriber:test"])
    smoke.main()
    return posted


def test_the_smoke_runs_the_image_confined_and_checks_each_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker()
    posted = _run(monkeypatch, docker)
    run = docker.calls[0]
    assert run[:2] == ("run", "-d") and run[-1] == "loom-transcriber:test"
    assert "--read-only" in run and ("--cap-drop", "ALL") == run[run.index("--cap-drop") :][:2]
    tmpfs = run[run.index("--tmpfs") + 1]
    assert tmpfs.startswith("/work:") and "uid=10001" in tmpfs and "mode=0700" in tmpfs
    assert [name for name, _ in posted] == [
        "two_speakers_60s.opus",
        "music_10min.opus",
        "two_speakers_60s.opus",
        "talk_with_frames.mp4",
    ]
    assert sum(1 for c in docker.calls if c[0] == "exec") == 4  # /work after each call
    name = run[run.index("--name") + 1]
    assert docker.calls[-1] == ("rm", "-f", name)


def test_a_call_that_leaves_a_file_in_work_fails_and_the_container_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker(left="job-0123456789abcdef")
    with pytest.raises(SystemExit, match="/work holds what a call left"):
        _run(monkeypatch, docker)
    assert docker.calls[-1][:2] == ("rm", "-f")


def test_the_files_it_posts_are_in_the_repository() -> None:
    assert smoke.CLIP.is_file()
    for name in ("music_10min.opus", "talk_with_frames.mp4"):
        assert (smoke.MEDIA / name).is_file()


def test_the_docker_smoke_workflow_builds_the_stt_target_and_runs_the_smoke() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/docker-smoke.yml").read_text())["jobs"]
    steps = jobs["transcriber"]["steps"]
    (build,) = [s for s in steps if s.get("uses", "").startswith("docker/build-push")]
    assert build["with"]["file"] == "extractor/Dockerfile"
    assert build["with"]["target"] == "stt"
    tag = build["with"]["tags"]
    run = next(s["run"] for s in steps if "docker_transcriber_smoke.py" in s.get("run", ""))
    assert run.endswith(f"docker_transcriber_smoke.py {tag}")
    assert any(s.get("with", {}).get("image-ref") == tag for s in steps)
