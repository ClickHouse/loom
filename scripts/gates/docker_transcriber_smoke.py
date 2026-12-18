#!/usr/bin/env python3
"""Smoke the transcriber image (`extractor/Dockerfile`, target `stt`) on its real models:

    python scripts/gates/docker_transcriber_smoke.py loom-transcriber:docker-smoke

It runs the image with a read-only root filesystem, a tmpfs at /work, every capability
dropped and Docker's default seccomp profile; waits for /healthz, which answers once the
startup check has transcribed the bundled clip; then posts the media fixtures and checks
each answer and that /work is empty after it. Stdlib only; the container it started is
removed on exit.
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CLIP = ROOT / "extractor" / "loom_extractor" / "stt" / "fixtures" / "two_speakers_60s.opus"
MEDIA = ROOT / "tests" / "fixtures" / "media"
START_S = 900  # the startup check loads every model and transcribes a minute of speech
CALL_S = 900


def _docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], check=check, capture_output=True, text=True)
    return done.stdout.strip()


def _wait_healthy(base: str, name: str) -> None:
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        if _docker("inspect", "-f", "{{.State.Running}}", name) != "true":
            raise SystemExit(f"the transcriber stopped:\n{_docker('logs', name)}")
        try:
            with urllib.request.urlopen(f"{base}/healthz", timeout=5) as r:
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(5)
    raise SystemExit(f"the transcriber was not healthy in {START_S} s:\n{_docker('logs', name)}")


def _post(base: str, token: str, path: Path, **params: str) -> tuple[int, dict[str, Any]]:
    query = urllib.parse.urlencode({"name": path.name, **params})
    req = urllib.request.Request(
        f"{base}/v1/extract?{query}",
        data=path.read_bytes(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=CALL_S) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _work_is_empty(name: str) -> None:
    left = _docker("exec", name, "ls", "-A", "/work")
    if left:
        raise SystemExit(f"/work holds what a call left: {left}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    image = parser.parse_args().image
    token = secrets.token_urlsafe(24)
    name = f"loom-transcriber-smoke-{secrets.token_hex(4)}"
    _docker(
        "run", "-d", "--name", name, "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=2g,uid=10001,gid=10001,mode=0700",
        "-e", f"LOOM_EXTRACTOR_TOKEN={token}", "-p", "127.0.0.1::8790", image,
    )  # fmt: skip
    try:
        port = _docker("port", name, "8790/tcp").splitlines()[0].rsplit(":", 1)[1]
        base = f"http://127.0.0.1:{port}"
        _wait_healthy(base, name)
        print("transcriber: healthy, the startup check passed")

        status, doc = _post(base, token, CLIP, format="audio")
        assert status == 200, doc
        turns = doc["transcript"]["turns"]
        labels = {t["speaker"] for t in turns if t["speaker"]}
        assert len(labels) >= 2, labels
        assert all(w["start"] is not None for t in turns for w in t["words"]), turns
        _work_is_empty(name)
        print(
            f"transcriber: the dialogue came back in {len(turns)} turns of {len(labels)} speakers"
        )

        status, doc = _post(base, token, MEDIA / "music_10min.opus", format="audio")
        assert (status, doc["error"]["code"]) == (422, "no_speech"), doc
        _work_is_empty(name)

        status, doc = _post(base, token, CLIP, format="audio", max_media_seconds="30")
        assert (status, doc["error"]["code"]) == (422, "too_long"), doc
        _work_is_empty(name)

        status, doc = _post(base, token, MEDIA / "talk_with_frames.mp4", format="video")
        assert status == 200, doc
        assert "visual" in doc["coverage"]["lost"], doc["coverage"]
        _work_is_empty(name)
        print("transcriber: music is no_speech, a long clip too_long, a video's pictures lost")
    finally:
        _docker("rm", "-f", name, check=False)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.exit(f"{' '.join(e.cmd)} failed: {e.stderr}")
