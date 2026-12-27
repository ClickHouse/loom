"""Every sender of an issue thread spells its media type and its feature word as the server
does: a put under another media type is refused as invalid input, and a sender that looks
for another word never finds it among `server_features` and withholds every record."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from loom import push_session

from server.knowledge.domain import issue_thread
from tests.unit.test_push_digest_parity import _constant

_WORKER = Path(__file__).resolve().parents[2] / "source_worker"
_SDK_TS = "sdk/typescript/src/push-session.ts"


def test_the_worker_names_the_servers_media_type_and_feature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker package is not installed beside the server's unit tests, so it is
    imported from its directory."""
    monkeypatch.syspath_prepend(str(_WORKER))
    worker = importlib.import_module("loom_source_worker.issue_thread")
    assert (worker.MEDIA_TYPE, worker.FEATURE) == (
        issue_thread.MEDIA_TYPE,
        issue_thread.PUT_FEATURE,
    )


def test_each_sdk_names_the_servers_media_type_and_feature() -> None:
    expected = (issue_thread.MEDIA_TYPE, issue_thread.PUT_FEATURE)
    assert (push_session.ISSUE_THREAD_MEDIA_TYPE, push_session.ISSUE_THREAD_PUT) == expected
    typescript = (
        _constant(_SDK_TS, "ISSUE_THREAD_MEDIA_TYPE"),
        _constant(_SDK_TS, "ISSUE_THREAD_PUT"),
    )
    assert typescript == expected
